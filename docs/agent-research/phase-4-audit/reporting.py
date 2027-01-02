"""Snapshot observations. These assertions establish symptoms."""

from fastapi.testclient import TestClient
import pytest

from forven.research_missions import queries, research_pilot as pilot
from tests.mission_helpers import act, scalar
from tests.test_research_delegation import (
    active as active,
    client as client,
    cycle,
    issue,
    paper as paper,
)


def test_manual_cancel_left_dispatched_without_runner(client: TestClient) -> None:
    issue(client, "autonomous")
    decision = cycle(client)["id"]
    entrusted = pilot.detail(decision)
    assert entrusted["state"] == "dispatched"
    mission = queries.detail(entrusted["mission_id"])
    assert "cancel" in mission["allowed_actions"]
    act(mission, "cancel", reason="Operator cancels the queued comparison.")
    assert scalar("SELECT status FROM research_attempts") == "cancelled"
    assert (
        scalar("SELECT status FROM agent_tasks WHERE type='research_comparison'")
        == "cancelled"
    )
    report = pilot.overview()
    detail = pilot.detail(decision)
    print(
        detail["state"],
        detail["reason"],
        detail["outcome"],
        report["policy"]["active_experiments"],
    )
    assert detail["state"] == "dispatched" and detail["outcome"] == "cancelled"
    (group,) = report["week"]["contributions"]["items"]
    assert group["pending"] == 1 and group["stopped"] == 0
    assert report["policy"]["active_experiments"] == 1
    assert not cycle(client)["id"]
    assert pilot.detail(decision)["state"] == "stopped"
    assert pilot.status()["active_experiments"] == 0


def test_terminal_outcomes_still_pending_in_brain(client: TestClient) -> None:
    from forven.api_domains import brain_console as console
    from forven.research_missions import worker

    issue(client, "autonomous")
    key = cycle(client)["id"]
    assert worker.process_one(delegated_only=True)
    assert cycle(client)["id"] is None
    detail = pilot.detail(key)
    assert detail["state"] == "completed"
    decision = console.decision_detail(detail["brain_id"])
    assert decision["linked_tasks"][0]["status"] == "done"
    assert decision["outcome_display"] == "pending"
    page = console.decisions(
        cycle_id=decision["cycle_id"],
        action_type=None,
        strategy_id=None,
        outcome="pending",
        has_tasks=None,
        hours=None,
        limit=10,
        offset=0,
    )
    assert page["total"] == 1
    print(
        "after reconciliation",
        detail["state"],
        detail["outcome"],
        decision["outcome_display"],
    )


def test_interrupted_attempt_reports_zero_failed(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from forven.research_missions import worker, execution

    def timeout(*args: object) -> None:
        raise TimeoutError

    issue(client, "autonomous")
    key = cycle(client)["id"]
    monkeypatch.setattr(execution, "run", timeout)
    assert worker.process_one(delegated_only=True)
    assert cycle(client)["id"] is None
    detail = pilot.detail(key)
    assert detail["state"] == "held"
    assert scalar("SELECT failure_class FROM research_attempts") == "timeout"
    (group,) = pilot.overview()["week"]["contributions"]["items"]
    assert (
        group["attempts"] == 1 and group["failed_attempts"] == 0 and group["held"] == 1
    )
