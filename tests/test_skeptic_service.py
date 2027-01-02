"""Use only fake completions. The real qualification is a separate developer command."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import nullcontext
from contextvars import ContextVar
import hashlib
import json
from pathlib import Path
from typing import NoReturn

import pytest

from forven import agent_billing, agent_context, db
from forven.agents import context, tool_registry
from forven.research_missions import (
    ledger, repository as repo, review_author, review_protocol as protocol, review_route as route, review_state,
    reviews, worker,
)
from forven.research_missions.models import MissionError
from forven.roster import REVIEW_TASK_TYPE, SKEPTIC_ID
from tests.mission_helpers import scalar
from tests.test_research_reviews import _command, _id, _queue, _response
from tests.test_research_reviews import original as original
from tests.test_research_reviews import profile as profile

NEGATIVE = '{"outcome":"contradicted","flags":[],"notes":[]}'
_BEFORE = ContextVar("before", default="")


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("socket.socket.connect", lambda *a: pytest.fail("Unexpected network call"))


def _candidate(mission: dict, infer: Callable[[dict, float], route.Completion]) -> route.Candidate:
    eid = _id(mission)
    return route.Candidate(eid, review_state.detail(eid)["packet_digest"], infer)


def _observe(packet: dict, timeout: float) -> None:
    assert agent_context.experiment_review_active()
    assert agent_context.current_agent_id.get() == SKEPTIC_ID
    assert agent_context.current_tools_context.get() == REVIEW_TASK_TYPE
    assert context._current_strategy_id_var.get() is None
    assert agent_context.current_claim.get() is None and _BEFORE.get() == ""
    assert not tool_registry.get_tools_for_agent("brain", "brain_cycle")
    assert 0 < timeout <= 150
    assert packet["source"] == "synthetic" and "conclusion" not in packet
    assert "This story" not in repo.encode(packet)
    assert scalar("SELECT COUNT(*) FROM research_reservations WHERE state='dispatched'") == 1


@pytest.mark.parametrize("local", [True, False])
def test_fresh_tool_free_worker_and_exact_profile_usage(
    original: dict, monkeypatch: pytest.MonkeyPatch, local: bool,
) -> None:
    calls: list[float] = []
    simulate = protocol.simulate

    def reasoning(packet: dict, timeout: float) -> route.Completion:
        assert local
        _observe(packet, timeout)
        calls.append(timeout)
        return route.Completion(NEGATIVE, 940, 19)

    def script(packet: dict, *, timeout: float) -> dict:
        assert not local
        _observe(packet, timeout)
        calls.append(timeout)
        return simulate(packet, timeout=timeout)

    monkeypatch.setattr(protocol, "simulate", script)
    with route.qualification(_candidate(original, reasoning)) if local else nullcontext():
        queued = _queue(original)
        assert queued["terms"]["max_tokens"] == (3264 if local else 40)
        inherited = context.set_tool_context("brain", strategy_id="S12345", tools_context="brain_cycle")
        token = _BEFORE.set("private caller notes")
        try:
            assert worker.process_one() and not worker.process_one()
            assert _BEFORE.get() == "private caller notes"
            assert agent_context.current_agent_id.get() == "brain"
            assert context._current_strategy_id_var.get() == "S12345"
        finally:
            _BEFORE.reset(token)
            context.reset_tool_context(inherited)
        view = review_state.detail(_id(original))
        assert view["state"] == "reviewed" and len(calls) == 1
        assert view["mode"] == "observation" and not view["eligible"]
        assert view["review"]["usage"]["tokens"] == (959 if local else 40)
        assert not view["review"]["usage"]["pending_tokens"]
        with db.get_db() as conn:
            result = conn.execute(
                "SELECT * FROM agent_model_calls WHERE agent_id=?", (SKEPTIC_ID,),
            ).fetchone()
            assert (result["provider"], result["model_id"]) == (queued["terms"]["provider"], queued["terms"]["model"])
            assert (result["input_tokens"], result["output_tokens"]) == ((940, 19) if local else (32, 8))
            assert result["cost_usd"] == 0
        assert scalar("SELECT COUNT(*) FROM agent_model_calls") == 2
    assert route.terms() == protocol.TERMS
    historical = review_state.detail(_id(original))
    assert historical["review"]["summary"] == view["review"]["summary"]
    assert historical["terms"] == queued["terms"] and not historical["eligible"]


def test_route_bound_to_one_packet_no_fallback(original: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    def never(*args: object, **kwargs: object) -> NoReturn:
        pytest.fail("The requested route is offline or has the wrong evidence.")

    monkeypatch.setattr(protocol, "simulate", never)
    eid = _id(original)
    scripted = review_state.detail(eid)
    with route.qualification(route.Candidate(eid, "d" * 64, never)):
        assert not review_state.detail(eid)["allowed_actions"]
    with route.qualification(_candidate(original, never)):
        with pytest.raises(MissionError):
            reviews.execute(eid, _command(scripted))
        _queue(original)
    assert worker.process_one() and not worker.process_one()
    view = review_state.detail(eid)
    assert view["state"] == "blocked" and not view["allowed_actions"]
    assert scalar("SELECT COUNT(*) FROM research_reservations") == 1
    assert scalar("SELECT COUNT(*) FROM research_review_reports") == 0


@pytest.mark.parametrize("fault,state", [
    ("wrong_outcome", "settled"), ("narrative", "settled"), ("wrong_note", "settled"),
    ("too_much_input", "overrun"), ("too_much_output", "overrun"), ("missing", "held"), ("timeout", "held"),
])
def test_one_request_no_publication_or_lost_charge(original: dict, fault: str, state: str) -> None:
    sends = []

    def infer(packet: dict, timeout: float) -> route.Completion:
        sends.append(timeout)
        if fault == "timeout":
            raise TimeoutError
        text = {
            "narrative": "private model error",
            "wrong_outcome": NEGATIVE.replace("contradicted", "supported_in_scope"),
            "wrong_note": NEGATIVE.replace('"notes":[]', '"notes":["prior:ABCD"]'),
        }.get(fault, NEGATIVE)
        return route.Completion(text, 3073 if fault == "too_much_input" else 40,
                                193 if fault == "too_much_output" else 0 if fault == "missing" else 3)

    with route.qualification(_candidate(original, infer)):
        _queue(original)
        assert worker.process_one() and not worker.process_one() and len(sends) == 1
        view = review_state.detail(_id(original))
    assert view["state"] == "blocked" and not view["allowed_actions"] and not view["eligible"]
    assert "private model error" not in json.dumps(view)
    assert not scalar("SELECT COUNT(*) FROM research_review_reports")
    assert scalar("SELECT state FROM research_reservations WHERE route=?", ledger.SKEPTIC_ROUTE[0]) == state
    assert view["review"]["usage"]["pending_tokens"] == (3264 if state == "held" else 0)
    assert scalar("SELECT COUNT(*) FROM agent_model_calls") == (1 if state == "held" else 2)
    assert not scalar("SELECT COUNT(*) FROM research_review_returns")
    if state == "settled":
        assert view["review"]["usage"]["tokens"] == 43


def test_normal_billing_cannot_request_the_review_model() -> None:
    for provider in ("local_skeptic", " LOCAL_SKEPTIC "):
        with pytest.raises(agent_context.BillingHold, match="authorized mission"):
            agent_billing.reserve_call(provider, ledger.SKEPTIC_ROUTE[1], agent_id="brain", task_id=0, token="")


def test_application_replays_each_frozen_candidate_input_after_storage() -> None:
    from scripts.skeptic_service_probe import render_question

    archive = Path(__file__).resolve().parents[1] / "docs/agent-research/phase-2-audit"
    frozen = json.loads((archive / "freeze.json").read_text(encoding="utf-8"))["records"]
    records = [json.loads(line) for line in (archive / "packets.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(frozen) == len(records) == 24
    for record in records:
        packet = json.loads(repo.encode(record["evidence"]))
        assert repo.digest(packet) == frozen[record["name"]]["packet"]
        actual = hashlib.sha256(render_question(packet).encode()).hexdigest()
        assert actual == frozen[record["name"]]["inputs"]["with_checks"]


def test_calculated_context_is_cited_and_separate_from_the_scientific_check() -> None:
    from tests.research_review_cases import packet
    from tests.skeptic_challenges import challenges

    cases = challenges()
    for name, codes in {
        "Y01": ["relative_loss"], "Y11": ["equal_volume", "near_limit"], "Y17": ["relative_loss", "reversal"],
        "Y03": [], "Y06": [], "Y19": [], "Y09": [], "Y10": [],
    }.items():
        data = packet(name, *cases[name])
        digest = repo.digest(data)
        context_items = review_state.measured_context(data)
        assert [item["code"] for item in context_items] == codes
        expected = [item["id"] for item in data["evidence"]]
        for item in context_items:
            assert item["evidence_ids"] == (expected[:2] if data["subject"] == "strategy" else expected)
        assert repo.digest(data) == digest


def test_changed_profile_receipt_split_is_not_verified_by_the_total(original: dict) -> None:
    _queue(original)
    assert worker.process_one()
    assert review_state.detail(_id(original))["state"] == "reviewed"
    with db.get_db_immediate() as conn:
        conn.execute(
            "UPDATE agent_model_calls SET input_tokens=33,output_tokens=7 WHERE agent_id=?", (SKEPTIC_ID,),
        )
    held = review_state.detail(_id(original))
    assert held["state"] == "blocked" and not held["allowed_actions"] and not held["eligible"]
    assert not held["review"]["objections"][0]["allowed_actions"]


def test_saved_first_review_settles_once_after_interruption(original: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = []

    def infer(packet: dict, timeout: float) -> route.Completion:
        seen.append(timeout)
        return route.Completion(NEGATIVE, 923, 17)

    def interrupted(call: str, usage: dict) -> NoReturn:
        raise RuntimeError("simulated restart")

    with route.qualification(_candidate(original, infer)):
        queued = _queue(original)
        with monkeypatch.context() as m:
            m.setattr(agent_billing, "settle_call", interrupted)
            assert worker.process_one()
        view = review_state.detail(_id(original))
        assert "reconcile" in view["allowed_actions"] and not view["review"]["summary"]
        assert view["review"]["usage"]["pending_tokens"] == 3264
        decision = _command(view, action="reconcile")
        done = reviews.execute(_id(original), decision)
        assert done == reviews.execute(_id(original), decision)
        assert done["state"] == "reviewed" and not done["eligible"]
        assert done["review"]["id"] == queued["review"]["id"] and done["review"]["usage"]["tokens"] == 940
        assert scalar("SELECT COUNT(*) FROM agent_model_calls") == 2 and len(seen) == 1
        assert not worker.process_one()


def test_cancellation_with_route_offline_keeps_private_reason(original: dict) -> None:
    with route.qualification(_candidate(original, lambda *_: pytest.fail("Must not dispatch"))):
        _queue(original)
    view = review_state.detail(_id(original))
    assert view["terms"] == route.LOCAL_TERMS and view["allowed_actions"] == ["cancel"]
    stopped = reviews.execute(_id(original), _command(view, action="cancel", reason="Operator note stays private"))
    assert stopped["state"] == "blocked" and not worker.process_one()
    assert scalar("SELECT reason FROM research_events WHERE action='cancel'") == "Operator note stays private"
    assert scalar("SELECT error FROM agent_tasks WHERE agent_id=?", SKEPTIC_ID) == "Operator cancelled the review."


def _ask(view: dict) -> protocol.ResponseCommand:
    ids = view["review"]["objections"][0]["evidence_ids"]
    return protocol.ResponseCommand.model_validate(
        _response(view, action="ask_author", reason="Private instruction text", evidence_ids=ids),
    )


def test_operator_can_reconstruct_cancelled_assignments_and_author_requests(original: dict) -> None:
    eid = _id(original)
    first = _queue(original)
    reviews.execute(eid, _command(first, action="cancel", reason="Wait for the next session."))
    latest = _queue(original)
    assert worker.process_one()
    page = review_state.events(eid, limit=2)
    current = review_state.detail(eid)
    assert page["version"] == current["version"] and len(page["items"]) == 2 and page["next_cursor"]
    observed = reviews.execute(latest["review"]["id"], _ask(current))
    complete = review_state.events(eid)
    assert complete["version"] == observed["version"] == page["version"] + 1
    assert not complete["next_cursor"] and complete["items"][0]["action"] == "ask_author"
    assert complete["items"][0]["reason"] == "Private instruction text" and "Private instruction" not in str(observed)
    older = review_state.events(eid, cursor=int(page["next_cursor"]))
    assert [*page["items"], *older["items"]] == complete["items"][1:]
    cancelled, created = older["items"][-2:]
    assert cancelled["review_id"] == created["review_id"] == first["review"]["id"] != latest["review"]["id"]
    assert cancelled["reason"] == "Wait for the next session." and created["action"] == "create"
    assert all(set(item) == {"review_id", "sequence", "action", "actor", "reason", "created_at"}
               for item in complete["items"])
    assert all(item["actor"] == "operator" or item["reason"] is None for item in complete["items"])
    with pytest.raises(MissionError):
        review_state.events(first["review"]["id"])


def test_author_cannot_assert_an_estimate_with_insufficient_evidence() -> None:
    message = review_author._measurement({
        "code": "throughput", "status": "unavailable", "value": 104.65, "threshold": 10.,
        "message": "Too few distinct results.", "unit": "percent",
    })
    assert "unavailable" in message and "104" not in message and "measured" not in message


def test_readback_from_verified_author_spends_no_tokens_and_cannot_resolve(original: dict) -> None:
    _queue(original)
    assert worker.process_one()
    view = review_state.detail(_id(original))
    rid = view["review"]["id"]
    assert "ask_author" in view["review"]["objections"][0]["allowed_actions"]
    body = scalar("SELECT body_json FROM research_review_reports")
    command = _ask(view)
    with pytest.raises(MissionError):
        reviews.execute(rid, command.model_copy(update={"evidence_ids": command.evidence_ids[:1]}))
    answered = reviews.execute(rid, command)
    assert reviews.execute(rid, command) == answered
    issue = answered["review"]["objections"][0]
    (reply,) = issue["responses"]
    assert reply["actor"] == "simulation-agent" and reply["action"] == "respond"
    assert reply["evidence_ids"] == issue["evidence_ids"] and "Private instruction" not in reply["reason"]
    assert "Throughput" in reply["reason"] and "Confirmation" in reply["reason"]
    assert not ({"respond", "ask_author"} & set(issue["allowed_actions"]))
    assert "refuted" in issue["allowed_actions"] and not answered["eligible"]
    with pytest.raises(MissionError):
        reviews.execute(rid, _ask(answered))
    assert scalar("SELECT body_json FROM research_review_reports") == body
    assert scalar("SELECT COUNT(*) FROM agent_model_calls") == 2 and not worker.process_one()


@pytest.mark.parametrize("fault", ["agent", "task"])
def test_unavailable_author_cannot_be_impersonated(original: dict, fault: str) -> None:
    _queue(original)
    assert worker.process_one()
    view = review_state.detail(_id(original))
    with db.get_db_immediate() as conn:
        if fault == "agent":
            conn.execute("UPDATE agents SET enabled=0 WHERE id='simulation-agent'")
        else:
            conn.execute("UPDATE agent_tasks SET input_data='{}' WHERE agent_id='simulation-agent'")
    current = review_state.detail(_id(original))
    assert "ask_author" not in current["review"]["objections"][0]["allowed_actions"]
    with pytest.raises(MissionError):
        reviews.execute(view["review"]["id"], _ask(view))
    assert scalar("SELECT COUNT(*) FROM research_review_responses") == 0
