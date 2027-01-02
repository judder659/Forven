"""Disposable profiles. The real selection engine or an isolated queue, never an exchange or model."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
from uuid import uuid4

import pytest
from pydantic import ValidationError

from forven import db
from forven.research_missions import (
    assessments, commands, execution, lineage, queries, repository as repo, review_protocol as protocol, review_state, reviews,
    settings_study, worker,
)
from forven.research_missions.models import CreateMission, MissionError, SettingsStudy
from tests import mission_helpers as helpers


@pytest.fixture
def enabled(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    helpers.enable(monkeypatch)
    monkeypatch.setenv("FORVEN_RESEARCH_PHASE2", "1")


def setting(**changes: object) -> dict:
    draft = helpers.draft(subject="setting", study=SettingsStudy().model_dump(),
                          objective="Compare fixed queues.", rule_digest=settings_study.rule_digest())
    del draft["market"], draft["timeframe"]
    return {**draft, **changes}


def test_setting_needs_opt_in_and_exact_control(enabled: None, monkeypatch: pytest.MonkeyPatch) -> None:
    for extra in ({"study": {"variant": 3}}, {"study": {"baseline": True}}, {"strategy_id": "S01234"},
                  {"market": "BTC/USDT"}, {"source": "local"}, {"owner": "brain"}, {"subject": "review"}):
        with pytest.raises(ValidationError):
            CreateMission.model_validate(setting(**extra))
    request = CreateMission.model_validate(setting())
    monkeypatch.delenv("FORVEN_RESEARCH_PHASE2")
    with pytest.raises(MissionError, match="disabled"):
        commands.create(request)
    assert "settings_study" not in queries.capability()
    monkeypatch.setenv("FORVEN_RESEARCH_PHASE2", "1")
    with pytest.raises(MissionError, match="changed"):
        commands.create(request.model_copy(update={"rule_digest": "a" * 64}))
    draft = commands.create(request)
    assert draft["study"] == SettingsStudy().model_dump() and draft["market"] is draft["timeframe"] is None
    assert commands.create(request) == draft
    assert helpers.scalar("SELECT COUNT(*) FROM research_missions") == 1


def test_other_mission_amendment_cannot_change_frozen_observation_history(
    enabled: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    limits = {**helpers.draft()["limits"], "max_experiments": 2, "max_tokens": 32}
    first = helpers.start(limits=limits)
    record = execution._record

    def pause(*args: object) -> None:
        record(*args)
        helpers.act(first, "pause")

    monkeypatch.setattr(execution, "_record", pause)
    assert worker.process_one()
    paused = queries.detail(first["id"])
    assert paused["state"] == "paused"
    assert [r["status"] for r in paused["experiments"][0]["runs"]] == ["measured", *["not_started"] * 3]
    assert paused["experiments"][0]["runs"][0] == {"scenario": "normal", "leg": "proposed", "status": "measured"}
    second = helpers.start()
    with db.get_db_immediate() as conn:
        lease = worker._take(conn)
    plan, _ = execution._load(lease)
    assert len(plan["prior_evidence_ids"]) == 1
    amended = helpers.act(paused, "amend", source="local", reason="Now compare local data.")
    assert amended["source"] == "local"
    with db.get_db() as conn:
        mission = repo.get(conn, second["id"])
        assert lineage.prior_ids(conn, mission, repo.latest(conn, second["id"])) == plan["prior_evidence_ids"]


@pytest.mark.parametrize("subject", ["strategy", "setting"])
def test_real_mission_frozen_assessment(enabled: None, subject: str, monkeypatch: pytest.MonkeyPatch) -> None:
    if subject == "strategy":
        mission = helpers.start(objective="Trust my private narrative, this will win.")
    else:
        mission = helpers.act(commands.create(CreateMission.model_validate(setting())), "start")
    assert mission["state"] == "active" and mission["schema_version"] == 2
    assert worker.process_one()
    result = queries.detail(mission["id"])
    assert result["state"] == "completed", (result["reason"], result["attempts"])
    experiment_id = result["experiments"][0]["id"]
    details = queries.experiment(experiment_id)
    plan = details["plan"]
    assert plan["declaration"]["subject"] == subject and repo.digest(plan) == details["plan_digest"]
    assert details["schema_version"] == 2
    if subject == "setting":
        assert not {"market", "timeframe", "minimum_trades"} & plan.keys()
        assert details["report"]["rollback_verified"] and details["minimum_trades"] is None
    else:
        assert details["conclusion"] == "contradicted"
        later = [details["report"][k] for k in ("proposed", "control")]
        assert [(leg["trades"], leg["marked_open"]) for leg in later] == [(32, 1), (80, 1)]
    with db.get_db() as conn:
        conn.execute("BEGIN")
        snapshot = conn.execute("SELECT * FROM research_assessments WHERE experiment_id=?", (experiment_id,)).fetchone()
        assessments.current(conn, assessments.experiment(conn, experiment_id), snapshot)
        packet = json.loads(snapshot["packet_json"])
        assert snapshot["packet_digest"] == repo.digest(packet)
        assert all(x not in snapshot["packet_json"] for x in (
            "Trust my private narrative", "simulation-agent", "conclusion", "protected_cutoff", "author",
            "objective", "supported_in_scope", "contradicted",
        ))
        assert [r["id"] for r in packet["evidence"]] == [
            row["id"] for row in details["evidence"] if row["kind"] == "preview" and row["leg"] and row["scenario"]
        ]
        assert {d["status"] for d in packet["diagnostics"]} <= {"pass", "not_applicable"}
        assert result["usage"]["tokens"] == 16 and result["usage"]["experiments"] == 1
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("UPDATE research_assessments SET packet_json='{}'")
    monkeypatch.delenv("FORVEN_RESEARCH_PHASE2")
    assert queries.experiment(experiment_id) == details
    assert review_state.detail(experiment_id)["allowed_actions"] == []
    monkeypatch.setenv("FORVEN_RESEARCH_PHASE2", "1")
    current = review_state.detail(experiment_id)
    assert current["allowed_actions"] == ["request"] and current["state"] == "unreviewed"
    request = protocol.ReviewCommand(
        command_id=uuid4().hex, action="request", expected_version=current["version"], reason="Observe this evidence.",
        packet_digest=current["packet_digest"], max_tokens=current["terms"]["max_tokens"], max_cost_microusd=0,
    )
    queued = reviews.execute(experiment_id, request)
    assert queued["state"] == "queued" and queued["allowed_actions"] == ["cancel"]
    assert reviews.execute(experiment_id, request) == queued
    with pytest.raises(MissionError, match="changed"):
        reviews.execute(experiment_id, request.model_copy(update={"command_id": uuid4().hex}))
    with pytest.raises(MissionError, match="not found"):
        queries.detail(queued["review"]["mission_id"])
    assert [m["id"] for m in queries.list_missions()["items"]] == [mission["id"]]
    assert worker.process_one()
    reviewed = review_state.detail(experiment_id)
    assert reviewed["state"] == "reviewed", reviewed["reason"]
    assert not reviewed["eligible"] and reviewed["allowed_actions"] == []
    review = reviewed["review"]
    assert review["usage"]["tokens"] == 40 and review["usage"]["pending_tokens"] == 0
    assert helpers.scalar("SELECT count(*) FROM agent_model_calls") == 2
    refreshed = queries.detail(mission["id"])
    assert refreshed["experiments"][0].pop("review_summary") == {
        "status": "completed", "open_objections": len(review["objections"]), "usage_held": False,
    }
    assert refreshed == result
    if subject == "setting":
        [item] = review["objections"]
        response = protocol.ResponseCommand(
            action="respond", command_id=uuid4().hex, expected_version=reviewed["version"], reason="Replay only.",
            objection_id=item["id"], evidence_ids=[item["evidence_ids"][0]],
        )
        replied = reviews.execute(review["id"], response)
        assert reviews.execute(review["id"], response) == replied
        assert replied["review"]["summary"] == review["summary"]
        assert "respond" not in replied["review"]["objections"][0]["allowed_actions"]
        decision = response.model_copy(update={"command_id": uuid4().hex, "action": "escalated",
                                               "expected_version": replied["version"]})
        final = reviews.execute(review["id"], decision)
        assert final["review"]["objections"][0]["allowed_actions"] == []
        assert not final["eligible"] and len(final["review"]["objections"][0]["responses"]) == 2
    else:
        assert not review["objections"]
    assert not worker.process_one()
    assert helpers.scalar("SELECT count(*) FROM agent_model_calls") == 2
