"""Stop and reporting regressions on an isolated profile with offline workers."""

from datetime import datetime, timedelta

from fastapi.testclient import TestClient
import pytest

from forven import db
from forven.api_domains import brain_console
from forven.research_missions import budgets, execution, mandates, policy, research_pilot as pilot, worker
from forven.research_missions.models import MissionError
from tests.mission_helpers import scalar
from tests.test_research_delegation import (
    ROOT, active as active, client as client, cycle, issue, paper as paper, proposal,
)


@pytest.mark.parametrize("damage", [False, True])
def test_stop_survives_expired_unsent_lease(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, damage: bool,
) -> None:
    issue(client, "autonomous")
    key = cycle(client)["id"]

    def crash(*args: object) -> None:
        raise SystemExit("After reservation")

    monkeypatch.setattr(budgets, "_authorize_send", crash)
    with pytest.raises(SystemExit):
        worker.process_one(delegated_only=True)
    assert scalar("SELECT state FROM research_reservations") == "reserved"
    assert scalar("SELECT state FROM agent_call_reservations") == "pending"
    # The declaration records its local inputs before requesting usage.
    # Stop preserves those records and can never publish an experiment.
    with db.get_db() as conn:
        declared = [tuple(row) for row in conn.execute("SELECT * FROM research_evidence ORDER BY rowid")]
    if damage:
        with db.get_db_immediate() as conn:
            conn.execute("UPDATE agent_call_reservations SET state='held'")
    future = (datetime.fromisoformat(scalar("SELECT lease_until FROM research_attempts"))
              + timedelta(seconds=2)).isoformat(timespec="microseconds")
    monkeypatch.setattr(policy, "now", lambda: future)
    result = issue(client, "stopped", version=1)
    assert result["effective_mode"] == "stopped"
    db.init_db()
    status = client.get(ROOT + "/status").json()
    assert status["effective_mode"] == "stopped" and status["version"] == 2
    assert status["active_experiments"] == int(damage)
    assert scalar("SELECT state FROM research_missions") == "cancelled"
    assert scalar("SELECT status FROM research_attempts") == ("stopping" if damage else "cancelled")
    assert scalar("SELECT state FROM research_reservations") == ("reserved" if damage else "released")
    assert scalar("SELECT state FROM agent_call_reservations") == ("held" if damage else "released")
    detail = pilot.detail(key)
    assert detail["receipt_hold"] is damage
    if damage:
        assert "Reconcile" in detail["reason"] and detail["usage"] is None
    assert not worker.process_one(delegated_only=True, policy_version=1)
    assert client.post(ROOT + "/check", json={"expected_version": 1}).status_code == 409
    assert not cycle(client, 2)["id"]
    assert scalar("SELECT COUNT(*) FROM agent_model_calls") == 0
    with db.get_db() as conn:
        assert [tuple(row) for row in conn.execute("SELECT * FROM research_evidence ORDER BY rowid")] == declared
    assert not scalar("SELECT COUNT(*) FROM research_experiments WHERE consumed_at IS NOT NULL OR report_json IS NOT NULL")
    assert not scalar("SELECT COUNT(*) FROM research_events WHERE action='usage_dispatched'")


def test_stop_commits_before_cleanup(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    issue(client, "autonomous")
    key = cycle(client)["id"]

    def interrupted(*args: object) -> None:
        raise MissionError("Cleanup unavailable", 503)

    with monkeypatch.context() as mp:
        mp.setattr(mandates, "settle", interrupted)
        stopped = issue(client, "stopped", version=1)
    assert stopped["version"] == 2 and "cleanup" in stopped["reason"].lower()
    assert pilot.status()["mode"] == "stopped"
    assert not worker.process_one(delegated_only=True, policy_version=1)
    assert not cycle(client, 2)["id"]
    assert pilot.detail(key)["state"] == "stopped"


def test_unfunded_offer_waits_for_corrected_grant(client: TestClient) -> None:
    issue(client, daily_tokens=15)
    result = cycle(client)
    assert not result["id"] and "daily" in result["reason"]
    assert scalar("SELECT COUNT(*) FROM research_decisions") == 0
    issue(client, version=1)
    item = pilot.detail(cycle(client, 2)["id"])
    assert item["actionable"] and item["plan"]["max_tokens"] == 16
    assert not cycle(client, 2)["id"]


def test_reissue_proven_empty_hold_does_not_reuse_approval(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    url, command = proposal(client)

    def hold(*args: object, **kwargs: object) -> None:
        raise MissionError("The daily research allowance cannot cover this comparison.")

    with monkeypatch.context() as mp:
        mp.setattr(mandates, "dispatch", hold)
        first = client.post(url, json=command).json()
    assert first["state"] == "held" and not cycle(client)["id"]
    issue(client, version=1)
    retry = pilot.detail(cycle(client, 2)["id"])
    assert retry["source_version"] == 2 and retry["state"] == "pending"
    assert client.post(url, json=command).json() == first
    assert scalar("SELECT COUNT(*) FROM research_grant_usage") == 0
    result = client.post(ROOT + "/decisions/" + retry["id"], json={**command, "policy_version": 2})
    assert result.json()["state"] == "dispatched"
    issue(client, "stopped", version=2)
    issue(client, "autonomous", version=3, daily_tokens=32, weekly_tokens=32)
    assert not cycle(client, 4)["id"]
    assert scalar("SELECT COUNT(*) FROM research_grant_usage") == 1


def test_decline_without_worker(client: TestClient) -> None:
    url, cmd = proposal(client)
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE agents SET enabled=0 WHERE id='simulation-agent'")
    item, = client.get(ROOT).json()["items"]
    assert item["declinable"] and not item["actionable"]
    assert client.post(url, json=cmd).status_code == 409
    assert client.post(url, json={**cmd, "action": "reject"}).json()["state"] == "rejected"
    assert not client.get(url).json()["declinable"]


def test_committed_capacity_is_distinct_from_usage(client: TestClient) -> None:
    issue(client, "autonomous")
    key = cycle(client)["id"]
    issue(client, "stopped", version=1)
    issue(client, version=2, scopes=["queue_replay"])
    report = pilot.overview()
    assert report["week"]["tokens"] == 0
    assert report["allowance"]["remaining"]["daily_tokens"] == 0
    committed = report["allowance"]["committed"]
    assert committed["daily_tokens"] == committed["weekly_tokens"] == 16
    assert policy.now() < committed["daily_reset_at"] <= committed["weekly_reset_at"]
    assert datetime.fromisoformat(committed["weekly_reset_at"]).weekday() == 0
    usage = pilot.detail(key)["usage"]
    assert usage["pending_tokens"] == usage["tokens"] == 0


@pytest.mark.parametrize("interrupted", [False, True])
def test_brain_and_worker_report_match_execution(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, interrupted: bool,
) -> None:
    issue(client, "autonomous")
    key = cycle(client)["id"]
    before = pilot.detail(key)
    assert brain_console.decision_detail(before["brain_id"])["outcome_display"] == "dispatched"
    if interrupted:
        def timeout(*args: object) -> None:
            raise TimeoutError

        monkeypatch.setattr(execution, "run", timeout)
    assert worker.process_one(delegated_only=True)
    assert not cycle(client)["id"]
    item = pilot.detail(key)
    expected = "held" if interrupted else "completed"
    decision = brain_console.decision_detail(item["brain_id"])
    assert decision["outcome_display"] == item["state"] == expected
    for outcome in ("pending", expected):
        page = brain_console.decisions(cycle_id=decision["cycle_id"], action_type=None, strategy_id=None,
            outcome=outcome, has_tasks=None, hours=None, limit=10, offset=0)
        assert page["total"] == len(page["items"]) == int(outcome == expected)
    group, = pilot.overview()["week"]["contributions"]["items"]
    assert group["attempts"] == 1 and group["failed_attempts"] == group["held"] == int(interrupted)
    assert group["negative"] == int(item["outcome"] == "contradicted")
