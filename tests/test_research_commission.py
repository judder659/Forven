"""Operator-only candidate proposal, with no trust override or external calls."""

import json
from datetime import datetime

from fastapi.testclient import TestClient
import pytest

from forven import db, strategy_creation
from forven.research_missions import (
    commission, experiments, policy, research_pilot as pilot, research_policy as grants,
    review_state, reviews, worker,
)
from tests.mission_helpers import scalar
from tests.test_research_delegated_paper import (
    _cycle, _row, at, book as book, enabled as enabled, isolated as isolated, profile as profile,
)
from tests.test_research_findings import client as client
from tests.test_research_mission_handoff import (
    consumer_index as consumer_index, favorable_lake as favorable_lake, lake_root as lake_root,
)
from tests.test_research_overlap_study import _grant
from tests.test_research_reviews import _command


@pytest.fixture
def comparison(book: list[int], favorable_lake: None, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(policy, "now", lambda: at(book[0]))
    monkeypatch.setattr("forven.agent_spend.utc_now", lambda: datetime.fromisoformat(policy.now()))
    pilot.change(_grant())
    assert _cycle()
    book[0] = 8
    key = _cycle()
    assert key and worker.process_one(delegated_only=True, policy_version=1)
    assert _cycle() is None

    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("Reading or submitting the brief must never rerun a comparison.")

    monkeypatch.setattr(experiments, "execute", forbidden)
    return key


def test_exact_brief_and_scripted_review_never_authorize_a_developer(
    comparison: str, client: TestClient,
) -> None:
    url = "/api/research/policy/decisions/" + comparison
    initial = client.get(url)
    assert initial.status_code == 200 and initial.headers["cache-control"] == "no-store, private"
    detail = initial.json()
    assert detail["outcome"] == "supported_in_scope", detail
    brief = detail["candidate"]
    assert brief["parent_mission_id"] == _row(detail["source_id"])["mission_id"]
    assert brief["task_id"] is None and not brief["can_submit"] and "independent" in brief["hold"]
    assert len(brief["evidence_ids"]) == len(set(brief["evidence_ids"])) == 4
    assert brief["control"] == experiments.CONTROL and brief["mechanism"] == experiments.RULE_DESCRIPTION
    assert "30 closes" in brief["disproof"]
    exp = brief["experiment_id"]
    report = json.loads(scalar("SELECT report_json FROM research_experiments WHERE id=?", exp))
    assert brief["cutoff"] == report["selection_end"]
    assert brief["proposed_trades"] == report["proposed"]["trades"]
    assert brief["control_trades"] == report["control"]["trades"]
    assert brief["gain_pp"] == report["difference_pp"] > 0
    assert brief["stressed_gain_pp"] == report["measurements"]["double_cost"]["difference_percentage_points"]["later"]
    assert client.get(url).json()["candidate"] == brief
    assert scalar("SELECT count(*) FROM agent_model_calls") == 1
    request = {"digest": brief["digest"], "confirm": "SUBMIT_IDEA"}
    endpoint = url + "/candidate"
    assert client.post(endpoint, json=request).status_code == 409
    assert client.post(endpoint + "?grant=1", json=request).status_code == 422
    for change in ({"force": True}, {"can_submit": True}, {"review_id": "trusted"}, {"confirm": "yes"}, {"digest": "bad"}):
        assert client.post(endpoint, json={**request, **change}).status_code == 422
    assert client.post(url.replace(comparison, detail["source_id"]) + "/candidate", json=request).status_code == 409
    assert client.post(endpoint, json={**request, "digest": "0" * 64}).status_code == 409
    reviews.execute(exp, _command(review_state.detail(exp)))
    assert worker.process_one()
    state = review_state.detail(exp)
    assert state["state"] == "reviewed" and not state["eligible"]
    revised = client.get(url).json()["candidate"]
    assert brief["digest"] != revised["digest"] and not revised["can_submit"]
    assert client.post(endpoint, json={**request, "digest": revised["digest"]}).status_code == 409
    assert client.post(endpoint, json=request).status_code == 409
    client.headers.pop("x-operator-key")
    assert client.post(endpoint, json=request).status_code == 401
    assert scalar("SELECT count(*) FROM agent_tasks WHERE type='generate_strategies'") == 0
    for table in ("idea_submissions", "gauntlet_workflows", "research_handoffs"):
        assert scalar(f"SELECT count(*) FROM {table}") == 0


def test_corrected_evidence_and_stopped_grant_hold_the_brief(
    comparison: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.research_missions import experiment_inputs

    first = pilot.detail(comparison)["candidate"]
    command = commission.Submit(digest=first["digest"], confirm="SUBMIT_IDEA")

    def changed(plan: dict) -> object:
        frame = experiment_inputs.load_inputs(plan)
        frame.iloc[5, frame.columns.get_loc("volume")] += 1
        return frame

    with monkeypatch.context() as modified:
        modified.setattr(experiments, "load_inputs", changed)
        corrected = pilot.detail(comparison)
        assert corrected["outcome"] == "unverified" and not corrected.get("candidate")
        with pytest.raises(commission.MissionError):
            commission.submit(comparison, command)
    pilot.change(grants.Change(expected_version=1, mode="stopped"))
    stopped = pilot.detail(comparison)["candidate"]
    assert not stopped["can_submit"] and "policy changed" in stopped["hold"]
    with pytest.raises(commission.MissionError, match="policy changed"):
        commission.submit(comparison, command)
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE trades SET net_pnl_pct=NULL WHERE opened_at<?", (at(0),))
    assert not pilot.detail(comparison).get("candidate")
    with pytest.raises(commission.MissionError):
        commission.submit(comparison, command)
    assert not scalar("SELECT COUNT(*) FROM idea_submissions")


def test_existing_operator_idea_cannot_be_relabelled_as_research(comparison: str) -> None:
    """An independent user submission can never manufacture research authority."""
    key = "research:" + comparison
    original = strategy_creation.submit_idea(submission_id=key, text="An unrelated ordinary operator idea")
    assert original["ok"]
    brief = pilot.detail(comparison)["candidate"]
    assert brief["task_id"] is None and not brief["can_submit"]
    with pytest.raises(commission.MissionError, match="independent"):
        commission.submit(comparison, commission.Submit(digest=brief["digest"], confirm="SUBMIT_IDEA"))
    assert scalar("SELECT COUNT(*) FROM idea_submissions") == 1
    assert scalar("SELECT COUNT(*) FROM research_commands WHERE operation='commission'") == 0


def test_restored_operator_task_keeps_its_exact_rule_cutoff_and_trials(comparison: str) -> None:
    """Storage replay only. No trust binding, review result, model or real worker is installed."""
    from fastapi import HTTPException

    from forven.agents.context import reset_tool_context, set_tool_context
    from forven.backtesting import register_backtesting_strategy
    from forven.gauntlet.tasks import _prior_research_end
    from forven.hypotheses import create_hypothesis

    developer = strategy_creation.CREATION_AGENT_ID
    with db.get_db_immediate() as conn:
        conn.execute("INSERT OR REPLACE INTO agents(id,name,role,enabled) VALUES(?,?,?,1)",
                     (developer, "Developer", developer))
    decision = _row(comparison)
    with db.get_db() as conn, db.kv_read_scope(connection=conn):
        conn.execute("BEGIN")
        offer = commission._prepare(conn, decision, {})
    assert not offer.brief["can_submit"]
    # A separate, ordinary operator request. Restore only the historical
    # attribution to test downstream controls without changing eligibility.
    receipt = strategy_creation.submit_idea(submission_id="research:" + comparison, **offer.idea)
    assert receipt["ok"]
    with db.get_db_immediate() as conn:
        idea_digest = strategy_creation._idea_digest(offer.idea, "")
        metadata = commission._metadata(conn, offer, receipt["task_id"], idea_digest)
        conn.execute("""
            INSERT INTO research_commands(actor,operation,target,command_id,mission_id,request_digest,
                                           expected_version,response_json,created_at)
            VALUES('operator','commission',?,?,?,?,?,?,?)
        """, (comparison, comparison, decision["mission_id"], offer.brief["digest"], decision["version"],
              json.dumps(metadata), policy.now()))
    task, = db.claim_pending_agent_tasks(developer, limit=1)
    ref, key = task["display_id"], task["id"]
    assert key == receipt["task_id"]
    cutoff = datetime.fromisoformat(offer.brief["cutoff"])
    assert strategy_creation.observed_selection_end(ref) == cutoff
    strategy_creation.check_challenge_dispatch(key, json.loads(task["input_data"]))
    with pytest.raises(ValueError):
        strategy_creation.check_challenge_dispatch(key, {"operator_idea": {"text": "substitution"}})
    tokens = set_tool_context(developer, ref, tools_context="develop")
    try:
        idea = create_hypothesis(**{k: offer.idea[k] for k in (
            "title", "market_thesis", "mechanism", "target_assets", "target_timeframes",
        )}, lane="research", source_type="test")
        args = {"name": offer.idea["title"], "type": "rule_engine", "symbol": "BTC/USDT",
                "timeframe": "4h", "hypothesis_id": idea["id"]}
        proposed, control = experiments._rules()
        with pytest.raises(HTTPException, match="exact filtered"):
            register_backtesting_strategy({**args, "params": control}, worker_task=(developer, ref))
        assert scalar("SELECT count(*) FROM strategies WHERE origin_task_id=?", ref) == 0
        result = register_backtesting_strategy({**args, "params": proposed}, worker_task=(developer, ref))
    finally:
        reset_tool_context(tokens)
    sid = result["strategy_id"]
    assert result["stage"] == "quick_screen" and result["gauntlet_workflow_id"]
    assert scalar("SELECT count(*) FROM gauntlet_workflows WHERE status='pending'") == 1
    assert scalar("SELECT count(*) FROM gauntlet_steps WHERE attempt_count>0") == 0
    assert scalar("SELECT count(*) FROM research_reviews") == 0
    assert scalar("SELECT count(*) FROM research_handoffs") == 0
    assert strategy_creation.declared_registration_error(ref, idea["id"])
    with db.get_db_immediate() as conn:
        conn.execute("DELETE FROM agent_tasks WHERE id=?", (key,))
        conn.execute("""INSERT INTO agent_tasks(display_id,agent_id,type,status,created_at)
                        VALUES (?,?,'generate_strategies','done','2031-01-01')""", (ref, developer))
    assert strategy_creation.observed_selection_end(ref) is None
    assert _prior_research_end({"strategy_id": sid}) == (cutoff, False)
    assert strategy_creation.discovery_provenance(ref, strategy_id=sid) == {
        "task_id": key, "trials": 0, "preview_trials": 2,
    }
    retry = commission.Submit(digest=offer.brief["digest"], confirm="SUBMIT_IDEA")
    assert commission.submit(comparison, retry) == {"task_id": key, "disposition": "reused"}
    assert scalar("SELECT count(*) FROM idea_submissions") == 1
