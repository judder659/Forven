"""Public research leads are contextual and separate from measured comparison evidence."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from forven import agent_billing, db, hypotheses
from forven.research_missions import (
    experiment_inputs, experiments, policy, queries, references, review_protocol as protocol, review_state,
    review_worker, reviews, worker,
)
from forven.research_missions.models import Blocked
from tests.mission_experiment_candidate import seed_candidate
from tests.mission_helpers import scalar, start
from tests.test_data_next_readiness import consumer_index as consumer_index
from tests.test_data_next_readiness import lake_root as lake_root
from tests.test_research_mission_handoff import favorable_lake as favorable_lake
from tests.test_research_reviews import _command


@pytest.fixture
def recorded(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    # Source capture predates the fixed comparison clock, even on a later host.
    monkeypatch.setattr(hypotheses, "_now", lambda: "2025-01-01T00:00:00+00:00")
    with db.get_db_immediate() as conn:
        sid = seed_candidate(conn, cutoff="2026-01-01T00:00:00+00:00")
        conn.execute("UPDATE hypotheses SET lane='benchmarking',source_type='paper' WHERE id='H00012'")
    for note in ("Conflicting sample", "Positive sample"):
        hypotheses.add_hypothesis_artifact(
            hypothesis_id="H00012", source_type="paper", source_title=note,
            source_ref="https://research.invalid/lead?private-reference-parameter",
            claimed_edge="Persuasive author narrative", implementation_summary="Archived operator note",
            cached_content="Unrelated body", caveats=note if note.startswith("Conflicting") else None,
        )
    return sid


def test_freeze_context_and_contrary_refs_without_private_text_or_outcome_authority(recorded: str) -> None:
    with db.get_db() as conn:
        records = references.for_candidate(conn, recorded)
    assert len(records) == 2 and sum(item["has_caveats"] for item in records) == 1
    assert len({r["revision"] for r in records}) == 2 and all(r["use"] == "context_only" for r in records)
    assert all(r["reference"].startswith("HAT-") and r["recorded_at"] for r in records)
    assert not any(x in json.dumps(records) for x in (
        "https", "private-reference", "Archived", "Unrelated", "Persuasive", "Positive", "Conflicting",
    ))
    for denied in ({"external_benchmarking_enabled": False}, {"allowed_external_source_types": ["book"]},
                   {"research_sources": {"paper": {"enabled": False}}}):
        db.kv_set("forven:settings", {"research_settings": denied})
        with db.get_db() as conn, pytest.raises(Blocked, match="permissions"):
            references.for_candidate(conn, recorded)


def test_local_source_and_data_replacement_invalidate_review_without_retesting(
    favorable_lake: None, recorded: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FORVEN_RESEARCH_PHASE2", "1")
    # Attaching an existing registration never makes an earlier look disappear.
    first = start(source="local")
    assert worker.process_one()
    original = queries.experiment(first["experiments"][0]["id"])
    prior = [r["id"] for r in original["evidence"] if r["kind"] == "preview"]
    assert len(prior) == 4
    mission = start(source="local", strategy_id=recorded)
    assert worker.process_one()
    result = queries.detail(mission["id"])
    assert result["state"] == "awaiting_decision", result["reason"]
    exp = queries.experiment(result["experiments"][0]["id"])
    assert exp["plan"]["prior_evidence_ids"] == prior
    plan = exp["plan"]
    assert plan["registered_sources"] and plan["declaration"]["sources"] == [
        plan["data_digest"], plan["code_digest"], plan["feed_digest"],
        *(item["revision"] for item in plan["registered_sources"]),
    ]
    view = review_state.detail(exp["id"])
    assert view["allowed_actions"] == ["request"], view["reason"]
    packet = scalar("SELECT packet_json FROM research_assessments WHERE experiment_id=?", exp["id"])
    assert "HAT-" not in packet and "private-reference" not in packet and "Persuasive" not in packet
    assert policy.phase2_enabled()
    load = experiment_inputs.load_inputs

    def changed(plan: dict) -> object:
        frame = load(plan)
        frame.iloc[5, frame.columns.get_loc("volume")] += 1
        return frame

    with monkeypatch.context() as modified:
        modified.setattr("forven.research_missions.experiments.load_inputs", changed)
        stale = review_state.detail(exp["id"])
        assert stale["state"] == "stale" and not stale["allowed_actions"]
    with monkeypatch.context() as modified:
        modified.setattr("forven.data.get_dataset_source", lambda *_: "relabelled")
        stale = review_state.detail(exp["id"])
        assert stale["state"] == "stale" and not stale["allowed_actions"]
    db.kv_set("forven:settings", {"research_settings": {"external_benchmarking_enabled": False}})
    assert review_state.detail(exp["id"])["state"] == "stale"
    assert queries.experiment(exp["id"]) == exp
    assert scalar("SELECT COUNT(*) FROM agent_model_calls") == 2
    assert scalar("SELECT COUNT(*) FROM gauntlet_workflows") == 0


@pytest.mark.parametrize("change", ["registration", "during_reply", "after_charge", "before_settlement"])
def test_stale_local_inputs_cannot_publish_even_when_return_was_captured(
    favorable_lake: None, recorded: str, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    monkeypatch.setenv("FORVEN_RESEARCH_PHASE2", "1")
    monkeypatch.setenv("FORVEN_BACKTEST_PROCESS_ISOLATION", "0")
    monkeypatch.setattr("socket.socket.connect", lambda *args: pytest.fail("Unexpected transport"))
    mission = start(source="local", strategy_id=recorded)
    assert worker.process_one()
    eid = mission["experiments"][0]["id"]
    before = review_state.detail(eid)
    assert before["allowed_actions"] == ["request"]
    if change == "registration":
        with db.get_db_immediate() as conn:
            params = json.loads(conn.execute("SELECT params FROM strategies WHERE id=?", (recorded,)).fetchone()[0])
            conn.execute("UPDATE strategies SET params=? WHERE id=?", (json.dumps({**params, "variant": 2}), recorded))
        current = review_state.detail(eid)
        assert current["state"] == "stale" and not current["allowed_actions"]
        return
    reviews.execute(eid, _command(before))
    simulate = protocol.simulate

    def changed(plan: dict) -> object:
        frame = experiment_inputs.load_inputs(plan)
        frame.iloc[5, frame.columns.get_loc("volume")] += 1
        return frame

    def drift(packet: dict, *, timeout: float) -> dict:
        reply = simulate(packet, timeout=timeout)
        monkeypatch.setattr(experiments, "load_inputs", changed)
        return reply

    def stop(*args: object) -> None:
        raise SystemExit(2)

    if change == "during_reply":
        monkeypatch.setattr(protocol, "simulate", drift)
        assert worker.process_one()
    else:
        with monkeypatch.context() as context:
            if change == "before_settlement":
                context.setattr(agent_billing, "settle_call", stop)
            else:
                context.setattr(review_worker, "_finish", stop)
            with pytest.raises(SystemExit):
                worker.process_one()
        monkeypatch.setattr(experiments, "load_inputs", changed)
        later = datetime.fromisoformat(policy.now()) + timedelta(seconds=185)
        monkeypatch.setattr(policy, "now", lambda: later.isoformat(timespec="microseconds"))
        assert worker.process_one()
        if change == "before_settlement":
            held = review_state.detail(eid)
            posted = reviews.execute(eid, _command(held, action="reconcile"))
            assert posted == review_state.detail(eid)
    final = review_state.detail(eid)
    assert final["state"] == "stale" and not final["allowed_actions"]
    assert final["review"]["usage"]["tokens"] == 40 and not final["eligible"]
    assert scalar("SELECT COUNT(*) FROM research_review_reports") == 0
    assert scalar("SELECT COUNT(*) FROM agent_model_calls") == 2
    assert not worker.has_work()


def test_source_permissions_apply_to_the_origin_and_every_artifact(recorded: str) -> None:
    with db.get_db() as conn:
        # A source allowed today still cannot explain an older observation.
        with pytest.raises(Blocked, match="permissions"):
            references.for_candidate(conn, recorded, as_of="2024-12-31T23:59:59Z")
        assert len(references.for_candidate(conn, recorded, as_of="2024-12-31T20:00:00-04:00")) == 2

    db.kv_set("forven:settings", {"research_settings": {"allowed_external_source_types": ["paper"]}})
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE hypotheses SET source_type='book' WHERE id='H00012'")
        with pytest.raises(Blocked, match="permissions"):
            references.for_candidate(conn, recorded)
        conn.execute("UPDATE hypotheses SET lane='exploration',source_type='agent_original' WHERE id='H00012'")
        with pytest.raises(Blocked, match="permissions"):
            references.for_candidate(conn, recorded)
