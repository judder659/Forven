"""Phase 2 review faults. Replay the verified queue tape instead of repeatedly launching schedulers."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from collections.abc import Callable
from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3
from threading import Barrier
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from forven import agent_billing, db, migrations, strategy_creation
from forven.api_domains.tasks import get_task_containers
from forven.research_missions import (
    commands, policy, queries, review_protocol as protocol,
    review_state, review_worker, reviews, settings_study, settings_study_replay as replay, worker,
)
from forven.research_missions.models import Blocked, CreateMission, MissionError, SettingsStudy
from forven.routers.research_missions import router
from tests import mission_helpers as helpers


def _replay(root: Path, index: int, restart: bool, check: object) -> dict:
    if restart:
        return {"restored_limit": 2}
    tape = replay.workload(index)
    return {"baseline": replay.replay(tape, 2), "variant": replay.replay(tape, 4)}


def _start_setting(objective: str) -> dict:
    draft = helpers.draft(subject="setting", study=SettingsStudy().model_dump(), objective=objective,
                          rule_digest=settings_study.rule_digest())
    del draft["market"], draft["timeframe"]
    mission = helpers.act(commands.create(CreateMission.model_validate(draft)), "start")
    assert mission["state"] == "active", mission["reason"]
    return mission


def _compare(objective: str = "This story must not reach the Skeptic.") -> dict:
    mission = _start_setting(objective)
    assert worker.process_one()
    result = queries.detail(mission["id"])
    assert result["state"] == "completed", result["reason"]
    return result


@pytest.fixture
def profile(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    helpers.enable(monkeypatch)
    monkeypatch.setenv("FORVEN_RESEARCH_PHASE2", "1")
    monkeypatch.setattr(settings_study, "_invoke", _replay)


@pytest.fixture
def original(profile: None) -> dict:
    return _compare()


def _id(original: dict) -> str:
    return original["experiments"][0]["id"]


def _summary(original: dict) -> dict:
    current = queries.detail(original["id"])
    item = next(m for m in queries.list_missions()["items"] if m["id"] == original["id"])
    assert item == current
    summary = current["experiments"][0].pop("review_summary")
    # The child may add a history marker. It never reopens or rewrites the original.
    assert current == original
    return summary


def _command(view: dict, **changes: object) -> protocol.ReviewCommand:
    return protocol.ReviewCommand.model_validate({
        "command_id": uuid4().hex, "action": "request", "expected_version": view["version"],
        "reason": "Review the retained measurements.", "packet_digest": view["packet_digest"],
        "max_tokens": view["terms"]["max_tokens"], "max_cost_microusd": 0, **changes,
    })


def _queue(original: dict) -> dict:
    eid = _id(original)
    return reviews.execute(eid, _command(review_state.detail(eid)))


def _response(view: dict, **changes: object) -> dict:
    issue = view["review"]["objections"][0]
    return {
        "command_id": uuid4().hex, "expected_version": view["version"], "action": "respond",
        "reason": "Keep this limitation attached.", "evidence_ids": [issue["evidence_ids"][0]],
        "objection_id": issue["id"], **changes,
    }


def test_api_operator_only_bounded_body_citations_and_conflicts(original: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    app = FastAPI()
    app.include_router(router)
    key, operator = uuid4().hex, uuid4().hex
    monkeypatch.setenv("FORVEN_API_KEY", key)
    monkeypatch.setenv("FORVEN_OPERATOR_KEY", operator)
    client = TestClient(app, headers={"x-api-key": key, "x-operator-key": operator})
    eid = _id(original)
    path = f"/api/research/experiments/{eid}/reviews"
    initial = client.get(path).json()
    assert client.get(path + "/events").json() == {
        "experiment_id": eid, "version": 1, "items": [], "next_cursor": None,
    }
    for query in ("limit=0", "limit=101", "cursor=-1", "cursor=9223372036854775808"):
        assert client.get(path + "/events?" + query).status_code == 422
    request = _command(initial).model_dump()
    for change in ({"max_tokens": 39}, {"max_cost_microusd": 1}, {"packet_digest": "f" * 64}):
        assert client.post(path, json={**request, **change}).status_code == 409
    for forbidden in ({"actor": "brain"}, {"independent": True}, {"model": "other"}, {"action": "approve"}):
        assert client.post(path, json={**request, **forbidden}).status_code == 422
    assert helpers.scalar("SELECT COUNT(*) FROM research_reviews") == 0
    queued = client.post(path, json=request).json()
    assert queued["state"] == "queued" and worker.process_one()
    complete = client.get(path).json()
    assert complete["state"] == "reviewed" and complete["version"] > queued["version"]
    assert client.post(path, json=request).json() == queued
    assert client.post(path, json={**request, "reason": "New terms"}).status_code == 409
    item = complete["review"]
    responses = f"/api/research/reviews/{item['id']}/responses"
    intent = _response(complete)
    for changes in ({"evidence_ids": []}, {"evidence_ids": intent["evidence_ids"] * 2},
                    {"actor": "simulation-agent"}, {"action": "rerun"}, {"reason": "   "}, {"reason": "X" * 501},
                    {"evidence_ids": [uuid4().hex]}, {"evidence_ids": [*intent["evidence_ids"], uuid4().hex]}):
        assert client.post(responses, json={**intent, **changes}).status_code == 422
    assert client.get(path).json() == complete
    reply = client.post(responses, json=intent).json()
    assert client.post(responses, json=intent).json() == reply
    conflict = client.post(responses, json=_response(complete, action="refuted"))
    assert conflict.status_code == 409 and conflict.json()["detail"]["current"] == reply
    assert client.post(responses, json=_response(reply)).status_code == 409
    assert client.post(responses, json=_response(reply, action="accepted_risk")).status_code == 200
    assert client.post(responses, json=_response(client.get(path).json(), action="resolved")).status_code == 409
    client.headers.pop("x-operator-key")
    assert client.get(path + "/events").status_code == 401
    for method, url, body in (("GET", path, None), ("POST", path, request), ("POST", responses, intent)):
        assert client.request(method, url, json=body).status_code == 401
    assert helpers.scalar("SELECT COUNT(*) FROM research_review_commands") == 3
    assert helpers.scalar("SELECT COUNT(*) FROM agent_model_calls") == 2
    assert _summary(original) == {"status": "completed", "open_objections": 1, "usage_held": False}


def test_settings_unavailable_preserves_strategy_permission(profile: None, monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable() -> str:
        raise Blocked("unavailable", "Cannot verify the installed scheduler.")

    monkeypatch.setattr(settings_study, "rule_digest", unavailable)
    capability = queries.capability()
    assert capability["phase2_enabled"] and capability["rule_digest"] and "settings_study" not in capability
    assert helpers.start()["schema_version"] == 2


def test_partial_pairs_remember_missing_receipt_and_do_not_resume(
    profile: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _start_setting("Missing second observation.")

    def stop(root: Path, index: int, restart: bool, check: Callable[[], None]) -> dict:
        if index == 1:
            view = queries.detail(source["id"])["experiments"][0]
            assert [r["status"] for r in view["runs"]] == ["measured", "in_progress", "not_started", "not_started"]
            raise Blocked("unknown", "An interruption after starting the second pair.")
        return _replay(root, index, restart, check)

    monkeypatch.setattr(settings_study, "_invoke", stop)
    assert worker.process_one()
    current = queries.detail(source["id"])
    assert current["state"] == "blocked" and "resume" not in current["allowed_actions"]
    assert "no verified result" in current["next_action"]
    with pytest.raises(MissionError):
        helpers.act(current, "resume")
    closed = helpers.act(current, "close", reason="Retain the partial comparison.")
    assert "Evidence review" not in closed["next_action"]
    retained = closed["experiments"][0]
    assert [r["status"] for r in retained["runs"]] == ["measured", "unconfirmed", "skipped", "skipped"]
    assert [(e["scenario"], e["leg"]) for e in retained["evidence"] if e["kind"] == "preview"] == [
        ("primary", "baseline_first"),
    ]
    assert not retained["report"] and not worker.has_work()
    assert not review_state.detail(retained["id"])["allowed_actions"]


@pytest.mark.parametrize("action", ["pause", "cancel"])
def test_control_between_legs_of_a_settings_pair(
    profile: None, monkeypatch: pytest.MonkeyPatch, action: str,
) -> None:
    first = _start_setting("Stop during the first pair.")
    calls = []

    def stop(root: Path, index: int, restart: bool, check: Callable[[], None]) -> dict:
        calls.append((index, restart))
        if not index and not restart:
            helpers.act(first, action, reason="Test a stop while the copy is active.")
            check()
        return _replay(root, index, restart, check)

    monkeypatch.setattr(settings_study, "_invoke", stop)
    assert worker.process_one()
    current = queries.detail(first["id"])
    if action == "cancel":
        assert current["state"] == "cancelled" and calls == [(0, False)]
        assert [r["status"] for r in current["experiments"][0]["runs"]] == ["unconfirmed", *["skipped"] * 3]
        assert not worker.has_work()
        return
    assert current["state"] == "paused" and calls == [(0, False), (0, True)]
    assert [r["status"] for r in current["experiments"][0]["runs"]] == ["measured", *["not_started"] * 3]
    assert helpers.scalar("SELECT COUNT(*) FROM research_evidence WHERE kind='preview'") == 1
    assert helpers.act(current, "resume")["state"] == "active"
    assert worker.process_one() and queries.detail(first["id"])["state"] == "completed"
    assert calls == [(i, restart) for i in range(4) for restart in (False, True)]
    assert helpers.scalar("SELECT COUNT(*) FROM agent_model_calls") == 1
    audit = json.loads(helpers.scalar("SELECT payload_json FROM research_events WHERE action='evidence_verified'"))
    assert audit["trials"] == 2 and audit["simulations"] == 8


def test_review_does_not_displace_or_consume_an_idea_slot(original: dict) -> None:
    db.kv_set("forven:settings", {"research_settings": {"strategy_creation_max_in_flight": 1}})
    other = _start_setting("An independent authorized comparison.")
    assert strategy_creation.creation_task_counts()["in_flight"] == 1
    _queue(original)
    assert strategy_creation.creation_task_counts()["in_flight"] == 1
    assert worker.process_one() and queries.detail(other["id"])["state"] == "completed"
    assert strategy_creation.creation_task_counts()["in_flight"] == 0
    assert worker.process_one() and review_state.detail(_id(original))["state"] == "reviewed"


def test_concurrent_authorizations_create_one_call(original: dict) -> None:
    eid = _id(original)
    before = review_state.detail(eid)
    barrier = Barrier(2)

    def queue() -> str:
        barrier.wait(timeout=15)
        try:
            return reviews.execute(eid, _command(before))["state"]
        except MissionError as error:
            assert error.status == 409
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(queue) for _ in range(2)]
        assert sorted(f.result(timeout=30) for f in jobs) == ["conflict", "queued"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(worker.process_one) for _ in range(2)]
        assert sorted(f.result(timeout=30) for f in jobs) == [False, True]
    view = review_state.detail(eid)
    assert view["state"] == "reviewed" and view["review"]["usage"]["tokens"] == 40
    assert helpers.scalar("SELECT COUNT(*) FROM research_reviews") == 1
    assert helpers.scalar("SELECT COUNT(*) FROM agent_model_calls") == 2
    assert helpers.scalar("SELECT COUNT(*) FROM research_experiments") == 1
    assert helpers.scalar("SELECT COUNT(*) FROM research_evidence WHERE kind='preview'") == 4


def test_missing_required_cost_evidence_cannot_be_disposed_away(
    profile: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FORVEN_BACKTEST_PROCESS_ISOLATION", "0")
    db.kv_set("forven:settings", {"backtest_fee_bps": 0, "backtest_slippage_bps": 0})
    original = helpers.start()
    assert worker.process_one()
    eid = _id(original)
    _queue(original)
    assert worker.process_one()
    current = review_state.detail(eid)
    review = current["review"]
    issue = next(x for x in review["objections"] if x["code"] == "cost_stress")
    assert issue["severity"] == "material" and issue["kind"] == "open_question"
    for action in ("resolved", "refuted"):
        assert action not in issue["allowed_actions"]
        intent = protocol.ResponseCommand.model_validate(_response(
            current, action=action, objection_id=issue["id"], evidence_ids=issue["evidence_ids"],
        ))
        with pytest.raises(MissionError):
            reviews.execute(review["id"], intent)
    assert review_state.detail(eid) == current and queries.experiment(eid)["review_summary"]["open_objections"]
    # Prior builds could persist a disposition in spite of the missing check.
    # Keep the historical statement, and keep the problem open in both views.
    with db.get_db_immediate() as conn:
        conn.execute(
            """INSERT INTO research_review_responses
               (id,review_id,objection_id,actor,action,reason,evidence_json,created_at)
               VALUES(?,?,?,'operator','resolved','Historical decision',?,?)""",
            (uuid4().hex, review["id"], issue["id"], json.dumps(issue["evidence_ids"]), policy.now()),
        )
    after = review_state.detail(eid)
    assert not after["eligible"] and "A material objection remains unresolved." in after["holds"]
    assert queries.experiment(eid)["review_summary"]["open_objections"] == len(review["objections"])


def test_review_only_after_original_deadline_and_original_stays_terminal(
    original: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    later = datetime.fromisoformat(original["limits"]["deadline"]) + timedelta(days=1)
    monkeypatch.setattr(policy, "now", lambda: later.isoformat(timespec="microseconds"))
    expired = queries.detail(original["id"])
    assert "See Evidence review" in expired["next_action"]
    assert "A new comparison needs a new mission" in expired["next_action"]
    assert not expired["allowed_actions"]
    queued = _queue(original)
    rid = queued["review"]["mission_id"]
    assert rid != original["id"]
    with pytest.raises(MissionError) as hidden:
        commands.execute(rid, helpers.decision({"version": 1}, "cancel", reason="Cannot use parent controls"))
    assert hidden.value.status == 404
    tasks = [t for t in get_task_containers()["tasks"] if t["type"] == "review_experiment"]
    assert len(tasks) == 1 and tasks[0]["mission_id"] == original["id"]
    assert _summary(original)["status"] == "queued"
    assert worker.process_one() and not worker.has_work()
    assert review_state.detail(_id(original))["state"] == "reviewed"
    assert _summary(original)["open_objections"] == 1
    assert helpers.scalar("SELECT COUNT(DISTINCT call_key) FROM research_reservations") == 2
    assert helpers.scalar("SELECT COUNT(DISTINCT request_digest) FROM research_reservations") == 2
    assert helpers.scalar("SELECT SUM(input_tokens+output_tokens) FROM agent_spend_daily") == 56


@pytest.mark.parametrize("fault", ["off", "after_queue", "halt", "deadline", "lost", "approval", "price", "role"])
def test_unavailable_or_expired_dispatch_does_not_send(
    original: dict, fault: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    eid = _id(original)
    before = review_state.detail(eid)
    if fault == "off":
        monkeypatch.setenv("FORVEN_RESEARCH_PHASE2", "0")
        assert review_state.detail(eid)["allowed_actions"] == []
        with pytest.raises(MissionError):
            reviews.execute(eid, _command(before))
        return
    queued = _queue(original)
    mission_id = queued["review"]["mission_id"]
    if fault == "after_queue":
        monkeypatch.setenv("FORVEN_RESEARCH_PHASE2", "0")
        assert review_state.detail(eid)["allowed_actions"] == ["cancel"]
    elif fault == "halt":
        monkeypatch.setattr("forven.agents.experiment_review.is_system_paused", lambda: True)
    elif fault == "price":
        monkeypatch.setattr("forven.cost_pricing.resolve_rate", lambda *args: None)
    elif fault == "approval":
        monkeypatch.setattr("forven.research_missions.review_tasks.task_approval_blocks_resume", lambda *args: True)
    elif fault == "role":
        with db.get_db_immediate() as conn:
            conn.execute("UPDATE agent_tasks SET input_data='{}' WHERE type='review_experiment'")
    else:
        if fault == "lost":
            with db.get_db_immediate() as conn:
                assert worker._take(conn)
            assert review_state.detail(eid)["state"] == "running"
        then = datetime.fromisoformat(policy.now()) + timedelta(seconds=185 if fault == "lost" else 310)
        monkeypatch.setattr(policy, "now", lambda: then.isoformat(timespec="microseconds"))
    assert worker.process_one() and not worker.process_one()
    view = review_state.detail(eid)
    assert view["state"] == "blocked" and view["reason"] and not view["eligible"]
    assert helpers.scalar("SELECT COUNT(*) FROM research_reservations WHERE mission_id=?", mission_id) == 0
    assert helpers.scalar("SELECT COUNT(*) FROM research_review_reports") == 0


def test_cancel_releases_only_a_proven_unsent_request(original: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    eid = _id(original)
    _queue(original)
    revalidate = settings_study.revalidate

    def cancel_between_reserve_and_send(plan: dict, *, expected_digest: str) -> None:
        if helpers.scalar("SELECT COUNT(*) FROM research_reservations WHERE state='reserved'"):
            monkeypatch.setattr(settings_study, "revalidate", revalidate)
            current = review_state.detail(eid)
            reviews.execute(eid, _command(current, action="cancel"))
        revalidate(plan, expected_digest=expected_digest)

    monkeypatch.setattr(settings_study, "revalidate", cancel_between_reserve_and_send)
    assert worker.process_one()
    assert helpers.scalar("SELECT COUNT(*) FROM research_reservations WHERE state='released'") == 1
    assert review_state.detail(eid)["allowed_actions"] == ["request"]
    _queue(original)
    assert worker.process_one() and not worker.process_one()
    assert helpers.scalar("SELECT COUNT(*) FROM agent_model_calls") == 2


def test_cancel_after_dispatch_honors_late_receipt_without_publishing(
    original: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    eid = _id(original)
    _queue(original)
    simulate = protocol.simulate

    def cancel_during_call(packet: dict, *, timeout: float) -> dict:
        view = review_state.detail(eid)
        stopped = reviews.execute(eid, _command(view, action="cancel"))
        assert stopped["review"]["usage"]["pending_tokens"] == 40
        return simulate(packet, timeout=timeout)

    monkeypatch.setattr(protocol, "simulate", cancel_during_call)
    assert worker.process_one() and not worker.process_one()
    final = review_state.detail(eid)
    assert final["state"] == "blocked" and not final["allowed_actions"]
    assert final["review"]["usage"]["tokens"] == 40 and final["review"]["usage"]["pending_tokens"] == 0
    assert helpers.scalar("SELECT COUNT(*) FROM research_review_reports") == 0


@pytest.mark.parametrize("fault", ["missing_receipt", "failed_settlement", "unauthorized", "invented", "repeated"])
def test_disputed_or_invalid_review_never_retries_or_publishes(
    original: dict, fault: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _queue(original)
    simulate = protocol.simulate

    def fail(*args: object, **kwargs: object) -> None:
        raise RuntimeError("private provider transcript")

    def invalid(packet: dict, *, timeout: float) -> dict:
        result = simulate(packet, timeout=timeout)
        if fault == "invented":
            result["findings"][0]["evidence_ids"][0] = uuid4().hex
        elif fault == "unauthorized":
            result["action"] = "register_strategy"
        elif fault == "repeated":
            result["findings"] *= 2
        return result

    if fault == "failed_settlement":
        monkeypatch.setattr(agent_billing, "settle_call", fail)
    monkeypatch.setattr(protocol, "simulate", fail if fault == "missing_receipt" else invalid)
    assert worker.process_one() and not worker.process_one()
    view = review_state.detail(_id(original))
    assert "private provider" not in json.dumps(view)
    assert not view["eligible"] and not view["review"]["summary"]
    assert view["allowed_actions"] == (["cancel", "reconcile"] if fault == "failed_settlement" else [])
    assert view["review"]["usage"]["pending_tokens"] == (40 if fault in {"missing_receipt", "failed_settlement"} else 0)
    if fault == "failed_settlement":
        monkeypatch.setenv("FORVEN_RESEARCH_PHASE2", "0")
        action = _command(view, action="reconcile")
        settled = reviews.execute(_id(original), action)
        assert settled["review"]["usage"]["tokens"] == 40 and not settled["review"]["usage"]["pending_tokens"]
        assert settled["allowed_actions"] == []
        assert reviews.execute(_id(original), action) == settled
        assert helpers.scalar("SELECT COUNT(*) FROM agent_model_calls") == 2
    assert helpers.scalar("SELECT COUNT(*) FROM research_review_reports") == 0
    assert helpers.scalar("SELECT COUNT(*) FROM research_reviews") == 1
    assert _summary(original)["usage_held"] == (fault == "missing_receipt")
    if fault == "missing_receipt":
        assert view["state"] == "blocked" and "unconfirmed" in view["reason"]


@pytest.mark.parametrize("cut", ["after_return", "after_charge", "soft_failure"])
def test_verified_return_survives_lost_worker_and_never_sends_twice(
    original: dict, monkeypatch: pytest.MonkeyPatch, cut: str,
) -> None:
    eid = _id(original)
    _queue(original)

    def stop(*args: object) -> None:
        if cut == "soft_failure":
            raise RuntimeError("Interrupted after settlement")
        raise SystemExit(2)

    with monkeypatch.context() as child:
        if cut == "after_return":
            child.setattr(agent_billing, "settle_call", stop)
        else:
            child.setattr(review_worker, "_finish", stop)
        if cut == "soft_failure":
            assert worker.process_one()
        else:
            with pytest.raises(SystemExit):
                worker.process_one()
    db.init_db()
    monkeypatch.setattr(protocol, "simulate", lambda *args, **kwargs: pytest.fail("Second request"))
    if cut != "soft_failure":
        later = datetime.fromisoformat(policy.now()) + timedelta(seconds=185)
        monkeypatch.setattr(policy, "now", lambda: later.isoformat(timespec="microseconds"))
        assert worker.process_one()
    if cut == "after_return":
        held = review_state.detail(eid)
        assert held["state"] == "blocked" and "reconcile" in held["allowed_actions"]
        assert _summary(original) == {"status": "paused", "open_objections": 0, "usage_held": True}
        assert not get_task_containers(status="mission_running,mission_paused")["tasks"]
        blocked = get_task_containers(status="blocked")["tasks"]
        assert len(blocked) == 1 and blocked[0]["status"] == "blocked" and blocked[0]["mission_id"] == original["id"]
        reviews.execute(eid, _command(held, action="reconcile"))
    result = review_state.detail(eid)
    assert result["state"] == "reviewed" and result["review"]["usage"]["tokens"] == 40
    assert len(result["review"]["objections"]) == 1
    assert not get_task_containers(status="blocked")["tasks"]
    assert _summary(original) == {"status": "completed", "open_objections": 1, "usage_held": False}
    assert not worker.has_work() and not worker.process_one()
    assert helpers.scalar("SELECT COUNT(*) FROM agent_model_calls") == 2
    assert helpers.scalar("SELECT COUNT(*) FROM research_review_reports") == 1
    assert helpers.scalar("SELECT COUNT(*) FROM research_review_returns") == 1


def test_evidence_history_frozen_across_later_replays_and_upgrade(
    original: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    eid = _id(original)
    before = review_state.detail(eid)
    _queue(original)
    assert worker.process_one()
    reviewed = review_state.detail(eid)
    other = _compare("The opposite narrative.")
    second = queries.experiment(_id(other))
    assert second["plan"]["prior_evidence_ids"] == before["evidence_ids"]
    assert second["prior_observations"] == 4 and original["experiments"][0]["prior_observations"] == 0
    assert review_state.detail(eid) == reviewed
    assert not queries.experiment(eid)["plan"]["prior_evidence_ids"]
    db.init_db()
    assert review_state.detail(eid) == reviewed
    with db.get_db() as conn:
        assert migrations.apply_pending(conn) == []
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    for table in ("research_reviews", "research_review_reports", "research_review_commands", "research_objections"):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"), db.get_db_immediate() as conn:
            conn.execute(f"DELETE FROM {table}")
    monkeypatch.setattr(settings_study, "rule_digest", lambda: "0" * 64)
    stale = review_state.detail(eid)
    assert stale["state"] == "stale" and not stale["eligible"] and not stale["allowed_actions"]
    assert stale["review"]["objections"][0]["allowed_actions"] == []
    assert stale["review"]["summary"] == reviewed["review"]["summary"]
    with pytest.raises(MissionError):
        reviews.execute(stale["review"]["id"], protocol.ResponseCommand.model_validate(_response(reviewed)))
    assert helpers.scalar("SELECT COUNT(*) FROM research_review_responses") == 0


def test_late_settlement_of_a_parked_review_survives_a_second_interruption(
    original: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    eid = _id(original)
    _queue(original)
    settle = agent_billing.settle_call

    def after_lease_expired(call: str, usage: dict) -> None:
        at = datetime.fromisoformat(policy.now()) + timedelta(seconds=185)
        monkeypatch.setattr(policy, "now", lambda: at.isoformat(timespec="microseconds"))
        assert worker.process_one()
        assert review_state.detail(eid)["allowed_actions"] == ["cancel", "reconcile"]
        settle(call, usage)
        raise SystemExit(3)

    monkeypatch.setattr(agent_billing, "settle_call", after_lease_expired)
    with pytest.raises(SystemExit):
        worker.process_one()
    db.init_db()
    monkeypatch.setattr(protocol, "simulate", lambda *args, **kwargs: pytest.fail("Second request"))
    assert worker.has_work() and worker.process_one()
    final = review_state.detail(eid)
    assert final["state"] == "reviewed" and final["review"]["usage"]["tokens"] == 40
    assert not worker.has_work()
    assert helpers.scalar("SELECT COUNT(*) FROM agent_model_calls") == 2
    assert helpers.scalar("SELECT COUNT(*) FROM research_review_reports") == 1


def test_review_cannot_be_settled_as_the_author(original: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    _queue(original)
    settle = agent_billing.settle_call

    def wrong_owner(call: str, usage: dict) -> None:
        with db.get_db_immediate() as conn:
            conn.execute("UPDATE agent_call_reservations SET agent_id='simulation-agent' WHERE id=?", (call,))
        settle(call, usage)

    monkeypatch.setattr(agent_billing, "settle_call", wrong_owner)
    assert worker.process_one() and not worker.has_work()
    view = review_state.detail(_id(original))
    assert view["state"] == "blocked" and view["allowed_actions"] == ["cancel"]
    assert view["review"]["usage"]["pending_tokens"] == 40 and not view["review"]["usage"]["tokens"]
    assert helpers.scalar("SELECT COUNT(*) FROM agent_model_calls") == 1
    assert helpers.scalar("SELECT COUNT(*) FROM research_review_reports") == 0


def test_workload_seen_in_an_earlier_release_is_not_fresh(original: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    first = queries.experiment(_id(original))["plan"]
    monkeypatch.setattr(settings_study, "_code_digest", lambda root: "a" * 64)
    second = queries.experiment(_id(_compare()))["plan"]
    assert first["code_digest"] != second["code_digest"] and first["data_digest"] == second["data_digest"]
    assert len(second["prior_evidence_ids"]) == 4
