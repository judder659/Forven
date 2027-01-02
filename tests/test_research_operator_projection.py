"""Closed missions surface private review activity without exposing a child budget."""

from __future__ import annotations

from fastapi import HTTPException
import pytest

from forven import agent_billing, db
from forven.api_domains import agents_fleet, tasks
from forven.research_missions import queries, review_protocol, review_state, reviews, worker
from forven.roster import SKEPTIC_ID
from tests.mission_helpers import scalar
from tests.test_research_reviews import (
    _command, _id, _queue, _response, _summary, original as original, profile as profile,
)


def test_review_versions_follow_private_rounds_and_replies_without_advancing_parent(original: dict) -> None:
    parent = original["id"]
    eid = _id(original)
    initial = queries.events(parent)
    assert initial["review_versions"] == {}
    cursor = int(initial["next_cursor"])

    def check(view: dict) -> None:
        event_page = queries.events(parent, cursor=cursor)
        assert event_page["version"] == original["version"]
        assert event_page["items"] == [] and event_page["next_cursor"] == str(cursor)
        assert event_page["review_versions"] == {eid: view["version"]}
        assert view["review"]["mission_id"] not in str(event_page)

    first = _queue(original)
    check(first)
    cancelled = reviews.execute(eid, _command(first, action="cancel"))
    check(cancelled)
    second = _queue(original)
    assert second["version"] > cancelled["version"] and second["review"]["id"] != first["review"]["id"]
    check(second)
    assert worker.process_one()
    view = review_state.detail(eid)
    assert view["state"] == "reviewed", view["reason"]
    check(view)
    summary = _summary(original)
    for action in ("respond", "accepted_risk"):
        intent = review_protocol.ResponseCommand.model_validate(_response(view, action=action))
        reply = reviews.execute(view["review"]["id"], intent)
        assert reply["version"] > view["version"]
        assert _summary(original) == summary
        check(reply)
        view = reply


def test_running_review_counts_without_configurable_agent_or_brain_queue(original: dict) -> None:
    assert not agents_fleet.build_fleet()["has_reviews"]
    _queue(original)
    fleet = agents_fleet.build_fleet()
    assert fleet["has_reviews"] and fleet["totals"]["pending"] == 1
    with db.get_db_immediate() as conn:
        assert worker._take(conn)
    fleet = agents_fleet.build_fleet()
    assert fleet["run_counts"][SKEPTIC_ID] == {"running": 1, "blocked": 0, "failed": 0}
    assert fleet["totals"]["running"] == 1 and fleet["totals"]["pending"] == 0
    assert not any(agent["id"] == SKEPTIC_ID for agent in fleet["agents"])
    run, = tasks.get_task_containers(agent_id=SKEPTIC_ID, status="mission_running")["tasks"]
    assert run["mission_id"] == original["id"] and not run["mission_dismissible"]


def test_late_receipt_advances_review_cursor_while_parent_and_usage_stay_fixed(
    original: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    eid = _id(original)
    _queue(original)
    simulate = review_protocol.simulate
    stopped = {}

    def cancel_during_call(packet: dict, *, timeout: float) -> dict:
        view = review_state.detail(eid)
        cancelled = reviews.execute(eid, _command(view, action="cancel"))
        assert "reconcile" not in cancelled["allowed_actions"]
        stopped.update(version=cancelled["version"], summary=_summary(original))
        return simulate(packet, timeout=timeout)

    def unavailable(*args: object) -> None:
        raise RuntimeError("Settlement unavailable")

    monkeypatch.setattr(review_protocol, "simulate", cancel_during_call)
    monkeypatch.setattr(agent_billing, "settle_call", unavailable)
    assert worker.process_one()
    view = review_state.detail(eid)
    assert view["state"] == "blocked" and view["allowed_actions"] == ["reconcile"]
    assert _summary(original) == stopped["summary"]
    page = queries.events(original["id"])
    assert page["version"] == original["version"]
    assert page["review_versions"][eid] == view["version"] > stopped["version"]


@pytest.mark.parametrize("parked", [True, False])
def test_projected_blocks_match_runs_filters_and_dismissal(
    original: dict, monkeypatch: pytest.MonkeyPatch, parked: bool,
) -> None:
    _queue(original)

    def unavailable(*args: object) -> None:
        raise RuntimeError("Settlement unavailable")

    if parked:
        monkeypatch.setattr(agent_billing, "settle_call", unavailable)
    else:
        with db.get_db_immediate() as conn:
            conn.execute("UPDATE agent_tasks SET input_data='{}' WHERE type='review_experiment'")
    assert worker.process_one()
    fleet = agents_fleet.build_fleet()
    assert fleet["run_counts"][SKEPTIC_ID] == {"running": 0, "blocked": 1, "failed": 0}
    assert fleet["totals"]["blocked"] == 1 and fleet["totals"]["blocked_resumable"] == 0
    assert not fleet["attention"]["blocked"] and not fleet["attention"]["stuck"]
    assert not any(agent["id"] == SKEPTIC_ID for agent in fleet["agents"])
    task, = tasks.get_task_containers(status="blocked", agent_id=SKEPTIC_ID)["tasks"]
    raw, = [row for row in tasks.get_agent_tasks() if row["agent_id"] == SKEPTIC_ID]
    audit = tasks.get_task_container_audit(task["display_id"])["task"]
    for row in (raw, task, audit):
        assert row["mission_id"] == original["id"] and row["status"] == "blocked"
        assert row["mission_terminal"] is not parked and row["mission_dismissible"] is False
        assert "stored_status" not in row
    with pytest.raises(HTTPException) as declined:
        tasks.dismiss_agent_task(task["id"])
    assert declined.value.status_code == 409
    assert scalar("SELECT status FROM agent_tasks WHERE type='review_experiment'") == (
        "mission_paused" if parked else "mission_pending"
    )


def test_cancelled_review_can_leave_runs_while_keeping_the_saved_review(original: dict) -> None:
    first = _queue(original)
    reviews.execute(_id(original), _command(first, action="cancel"))
    task, = tasks.get_task_containers(agent_id=SKEPTIC_ID, status="cancelled")["tasks"]
    assert task["mission_terminal"] and task["mission_dismissible"]
    assert tasks.dismiss_agent_task(task["id"])["ok"]
    assert not agents_fleet.build_fleet()["has_reviews"]
    assert not tasks.get_task_containers(agent_id=SKEPTIC_ID)["tasks"]
    assert review_state.detail(_id(original))["review"]["id"] == first["review"]["id"]
