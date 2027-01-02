"""Rehearse decisions against isolated, authoritative records. No task is admitted by a read."""

from __future__ import annotations

import json
import sqlite3

import pytest

from forven import agent_billing, db
from forven.agent_context import BillingHold
from forven.research_missions import policy, portfolio, repository, review_tasks, shadow_decisions as shadow, worker
from forven.research_missions.models import Blocked
from tests.mission_helpers import act, create, draft, start
from tests.mission_paper_helpers import seed_book
from tests.test_research_mission_budgets import _allocate, _receipt
from tests.test_research_portfolio_proposals import at
from tests.test_research_reviews import _queue, original as original, profile as profile


def _event(mission_id: str, action: str) -> sqlite3.Row:
    with db.get_db() as conn:
        event = conn.execute("""
            SELECT 'mission' AS source,sequence,mission_id AS source_id,mission_id,version,created_at
            FROM research_events WHERE mission_id=? AND action=? ORDER BY sequence DESC LIMIT 1
        """, (mission_id, action)).fetchone()
        assert event
        return event


def _read(event: sqlite3.Row | dict) -> dict:
    with db.get_db() as conn:
        conn.execute("PRAGMA query_only=ON")
        result = shadow.decide(conn, event)
        assert shadow.valid_decision(result)
        return result


def test_completed_comparison_is_a_single_stop_and_never_exports_source_text(original: dict) -> None:
    event = _event(original["id"], "complete")
    decision = _read(event)
    assert decision["action"] == "stop"
    assert decision["evidence_count"] == 4
    assert decision["spent_microusd"] == decision["reserved_microusd"] == decision["unresolved_count"] == 0
    for private in (original["id"], original["objective"], original["experiments"][0]["id"]):
        assert private not in json.dumps(decision)
    with db.get_db_immediate() as conn:
        repository.event(conn, original["id"], "complete", policy.now(), reason="PRIVATE")
    assert _read(_event(original["id"], "complete"))["action"] == "superseded"
    assert _read(event) == decision
    assert _read(_event(original["id"], "start"))["action"] == "superseded"
    for changes in ({"source": "other"}, {"version": 1}, {"source_id": "alien"}, {"mission_id": "alien"},
                    {"sequence": -1}, {"created_at": "1900-01-01T00:00:00Z"}):
        missing = _read({**event, **changes})
        assert missing["action"] == "hold"
        assert missing["evidence_count"] is missing["spent_microusd"] is None


def test_completion_missing_receipts_holds_even_when_state_says_completed(profile: None) -> None:
    mission = create()
    with db.get_db_immediate() as conn:
        repository.change(conn, repository.get(conn, mission["id"]), "completed", "complete", policy.now())
    result = _read(_event(mission["id"], "complete"))
    assert result["action"] == "hold" and result["evidence_count"] == 0


def test_lost_mission_allocation_cannot_be_reported_as_free(original: dict) -> None:
    with db.get_db_immediate() as conn:
        conn.execute("DELETE FROM research_reservations WHERE mission_id=?", (original["id"],))
    result = _read(_event(original["id"], "complete"))
    assert result["action"] == "hold" and result["evidence_count"] == 4
    assert result["spent_microusd"] is result["reserved_microusd"] is result["unresolved_count"] is None


def test_review_is_observational_and_cannot_publish(original: dict) -> None:
    review = _queue(original)["review"]
    assert worker.process_one()
    result = _read(_event(review["mission_id"], "review_completed"))
    assert result["action"] == "hold"
    assert "review" in result["reason"].lower()
    assert result["unresolved_count"] == result["evidence_count"] == 0


@pytest.mark.parametrize("code", ["cancel", "deadline"])
def test_stopped_review_no_longer_has_an_active_worker(original: dict, code: str) -> None:
    mission_id = _queue(original)["review"]["mission_id"]
    with db.get_db_immediate() as conn:
        mission = repository.get(conn, mission_id)
        when = mission["deadline"] if code == "deadline" else policy.now()
        review_tasks.stop(conn, mission, when, "PRIVATE", code=code)
    assert _read(_event(mission_id, code))["action"] == "stop"


def test_cancelled_worker_acknowledges_one_stop(profile: None) -> None:
    mission = start()
    with db.get_db_immediate() as conn:
        lease = worker._take(conn)
    act(mission, "cancel", reason="PRIVATE")
    worker._stop(lease, Blocked("lost_lease", "PRIVATE"))
    assert _read(_event(mission["id"], "cancel"))["action"] == "stop"
    ack = _read(_event(mission["id"], "stop_acknowledged"))
    assert ack["action"] == "observe" and "acknowledged" in ack["reason"]


def test_delayed_usage_notice_uses_the_current_receipt(profile: None) -> None:
    mission = start(limits={**draft()["limits"], "max_cost_microusd": 100})
    call = _allocate(mission, tokens=16, micros=100)
    notices = [_event(mission["id"], action) for action in ("usage_reserved", "usage_dispatched")]
    assert all(_read(row)["reserved_microusd"] == 100 for row in notices)
    agent_billing.settle_call(call.id, _receipt(call, tokens=8, micros=45))
    settled = _read(_event(mission["id"], "usage_settled"))
    assert settled["action"] == "observe" and settled["spent_microusd"] == 45
    assert settled["reserved_microusd"] == settled["unresolved_count"] == 0
    assert all(_read(row) == settled for row in notices)


def test_held_then_reconciled_charge_shows_one_budget_owner(profile: None) -> None:
    mission = start(limits={**draft()["limits"], "max_cost_microusd": 1_000_000})
    call = _allocate(mission, tokens=16, micros=1_000_000)
    with pytest.raises(BillingHold):
        agent_billing.settle_call(call.id, {})
    held = _event(mission["id"], "usage_held")
    pending = _read(held)
    assert pending["action"] == "hold"
    assert pending["reserved_microusd"] == 1_000_000 and pending["unresolved_count"] == 1
    cancelled = act(mission, "cancel", reason="PRIVATE")
    pending_stop = _read(_event(mission["id"], "cancel"))
    assert pending_stop["action"] == "hold" and "PRIVATE" not in pending_stop["reason"]
    _receipt(call, tokens=6, micros=240_000)
    act(cancelled, "reconcile", reservation_id=call.id, reason="PRIVATE")
    settled = _read(_event(mission["id"], "reconcile"))
    assert settled["action"] == "observe" and settled["spent_microusd"] == 240_000
    assert settled["unresolved_count"] == settled["reserved_microusd"] == 0
    assert _read(held)["action"] == "superseded"


def test_operator_action_pause_and_expiry(profile: None, monkeypatch: pytest.MonkeyPatch) -> None:
    mission = start()
    assert _read(_event(mission["id"], "start"))["action"] == "observe"
    act(mission, "pause", reason="PRIVATE")
    pause = _event(mission["id"], "pause")
    decision = _read(pause)
    assert decision["action"] == "hold" and "paused" in decision["reason"]
    monkeypatch.setattr(policy, "now", lambda: mission["limits"]["deadline"])
    assert "elapsed" in _read(pause)["reason"]


def test_paper_revisions_and_operator_decisions(profile: None, monkeypatch: pytest.MonkeyPatch) -> None:
    for flag in ("FORVEN_RESEARCH_PHASE3", "FORVEN_RESEARCH_PORTFOLIO", "FORVEN_RESEARCH_PROPOSALS",
                 "FORVEN_API_CONTROL_PLANE_ONLY"):
        monkeypatch.setenv(flag, "1")
    monkeypatch.setattr(policy, "now", lambda: at(0))
    with db.get_db_immediate() as conn:
        seed_book(conn, at(0), windows=2)
    portfolio.scan(portfolio.Scan(include_previous=True))
    with db.get_db() as conn:
        observation = conn.execute("""
            SELECT 'observation' AS source,sequence,id AS source_id,NULL AS mission_id,1 AS version,created_at
            FROM research_portfolio_observations ORDER BY sequence DESC LIMIT 1
        """).fetchone()
        proposal = conn.execute("""
            SELECT 'proposal' AS source,sequence,id AS source_id,mission_id,version,created_at,evidence_digest
            FROM research_proposals
        """).fetchone()
    assert _read(observation)["action"] == "observe"
    assert _read({**observation, "version": 2})["action"] == "hold"
    decision = _read(proposal)
    assert decision["action"] == "hold" and decision["evidence_count"] is decision["reserved_microusd"] is None
    with monkeypatch.context() as later:
        later.setattr(policy, "now", lambda: at(1))
        assert "elapsed" in _read(proposal)["reason"]
    portfolio.decide(proposal["source_id"], portfolio.Decision(
        expected_version=1, action="dismiss", reason="outside_scope", evidence_digest=proposal["evidence_digest"],
    ))
    assert _read(proposal)["action"] == "superseded"
    with db.get_db_immediate() as conn:
        dismissed = conn.execute("""
            SELECT 'proposal' AS source,sequence,id AS source_id,mission_id,version,created_at
            FROM research_proposals WHERE version=2
        """).fetchone()
        conn.execute("""
            INSERT INTO research_portfolio_observations
            (id,cohort,window_start,window_end,metric_version,evidence_revision,body_json,created_at)
            SELECT 'other',cohort,window_start,window_end,metric_version,'new','PRIVATE',created_at
            FROM research_portfolio_observations WHERE sequence=?
        """, (observation["sequence"],))
    assert _read(dismissed)["action"] == "stop"
    assert _read({**dismissed, "mission_id": "other"})["action"] == "hold"
    assert _read(observation)["action"] == "hold"


def test_readback_rejects_unbounded_or_malformed_decisions(profile: None) -> None:
    result = _read(_event(create()["id"], "create"))
    assert result["reason"] in shadow.REASONS
    for change in ({"reason": "PRIVATE"}, {"action": "start"}, {"action": "stop"}, {"extra": 1},
                   {"evidence_count": True}, {"spent_microusd": -1}, {"unresolved_count": 1.1}):
        assert not shadow.valid_decision({**result, **change})
