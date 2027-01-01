"""The Phase 3 operator history is rebuilt from private, still-permitted observations."""

from __future__ import annotations

from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3

import pytest

from forven import db
from forven.research_missions import (
    assessments, experiments, findings, policy, queries, repository as repo, review_protocol, review_route,
    review_sources, review_state, reviews, settings_study, worker,
)
from tests.mission_helpers import scalar, start
from tests.test_data_next_readiness import consumer_index as consumer_index
from tests.test_data_next_readiness import lake_root as lake_root
from tests.test_research_mission_handoff import favorable_lake as favorable_lake
from tests.test_research_mission_samples import _selection
from tests.test_research_review_sources import recorded as recorded
from tests.test_research_reviews import _command, _id, _queue, _response
from tests.test_research_reviews import original as original
from tests.test_research_reviews import profile as profile
from tests.test_skeptic_service import NEGATIVE, _candidate


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORVEN_RESEARCH_PHASE2", "1")
    monkeypatch.setenv("FORVEN_BACKTEST_PROCESS_ISOLATION", "0")
    monkeypatch.setattr("socket.socket.connect", lambda *a: pytest.fail("Unexpected network call"))


def _read(mission: dict) -> dict:
    with db.get_db() as conn:
        conn.execute("BEGIN")
        before = conn.total_changes
        exp = assessments.experiment(conn, _id(mission))
        result = findings.project(conn, exp)
        assert conn.total_changes == before
        return result


def test_settings_history_is_stable_and_excludes_private_records(original: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    result = _read(original)
    assert result["subject"] == "setting" and result["source"] == "synthetic"
    assert result["conclusion"] == "contradicted" and result["control"] == settings_study.CONTROL
    assert "11 valid investigations from 12 attempts" in result["summary"]
    assert "0.00% to +2.19%" in result["summary"] and "10%" in result["summary"]
    assert result["summary"].count("14 valid rejections, 0 failures and 0 duplicates") == 2
    assert "Settings declaration v2" in result["scope"] and "176 to 216 minutes" in result["scope"]
    assert "4-slot host" in result["scope"] and "2 versus 4" in result["scope"]
    assert any("All four queues were seen during development" in item for item in result["limitations"])
    assert result["review_state"] == "unreviewed" and result["review_id"] is None
    assert result["review_version"] == 1 and len(result["evidence_digest"]) == 64
    assert result["measured_at"] == scalar("SELECT created_at FROM research_assessments")
    assert result["evidence_ids"] == [r["id"] for r in original["experiments"][0]["evidence"] if r["kind"] == "preview"]
    assert result["holds"] == review_state.detail(_id(original))["holds"]
    assert not any(field in json.dumps(result) for field in (
        "This story", "tokens", "agent_model_calls", "task_id", "claims", "data_digest", "prior_evidence_ids",
    ))
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE agents SET enabled=0,name='Other',model='different',model_id='unavailable'")
    monkeypatch.setattr(policy, "now", lambda: "2030-01-01T00:00:00.000000+00:00")
    assert _read(original) == result
    assert scalar("SELECT COUNT(*) FROM agent_model_calls") == 1


def test_review_and_dispositions_change_version_without_granting_trust(original: dict) -> None:
    before = _read(original)
    record = _queue(original)
    queued = _read(original)
    assert queued["review_state"] == "queued" and queued["review_id"] == record["review"]["id"]
    assert worker.process_one()
    reviewed = _read(original)
    view = review_state.detail(_id(original))
    assert reviewed["review_state"] == "reviewed" and reviewed["holds"] == view["holds"]
    reply = _response(view, action="resolved", reason="PRIVATE-DISPOSITION")
    cmd = review_protocol.ResponseCommand.model_validate(reply)
    decision = reviews.execute(view["review"]["id"], cmd)
    after = _read(original)
    assert after["review_version"] == decision["version"] and "PRIVATE-DISPOSITION" not in json.dumps(after)
    history = [before, queued, reviewed, after]
    assert len({item["evidence_digest"] for item in history}) == 4
    for item in history:
        assert any("Observation only" in hold for hold in item["holds"])
        assert item["evidence_ids"] == before["evidence_ids"] and item["summary"] == before["summary"]
    assert reviews.execute(view["review"]["id"], cmd) == decision
    with db.get_db_immediate() as conn:
        conn.execute("DELETE FROM agents WHERE id='simulation-agent'")
    assert _read(original) == after
    assert scalar("SELECT COUNT(*) FROM agent_model_calls") == 2


def test_withdrawn_or_cancelled_review_cannot_supply_an_endorsement(original: dict) -> None:
    pending = _queue(original)
    reviews.execute(_id(original), _command(pending, action="cancel", reason="Private cancellation"))
    stopped = _read(original)
    assert stopped["review_state"] == "blocked" and "Private cancellation" not in json.dumps(stopped)
    assert stopped["holds"] and scalar("SELECT COUNT(*) FROM agent_model_calls") == 1


def test_author_readback_and_operator_decision_must_match_their_own_events(original: dict) -> None:
    _queue(original)
    assert worker.process_one()
    view = review_state.detail(_id(original))
    review = view["review"]
    request = _response(view, action="ask_author", evidence_ids=review["objections"][0]["evidence_ids"])
    updated = reviews.execute(review["id"], review_protocol.ResponseCommand.model_validate(request))
    readback = _read(original)
    assert readback["review_version"] == updated["version"]
    assert "Automated evidence readback" not in json.dumps(readback)
    decision = _response(updated, action="accepted_risk")
    reviews.execute(review["id"], review_protocol.ResponseCommand.model_validate(decision))
    after = _read(original)
    assert after["holds"] and after["evidence_digest"] != readback["evidence_digest"]
    with db.get_db_immediate() as conn:
        conn.execute("DROP TRIGGER research_review_responses_deny_UPDATE")
        conn.execute("UPDATE research_review_responses SET action='resolved' WHERE action='accepted_risk'")
    with pytest.raises(findings.Unavailable):
        _read(original)


def test_clock_rollback_excludes_future_measurement_and_subsequent_review(
    original: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    measured = datetime.fromisoformat(_read(original)["measured_at"])
    with monkeypatch.context() as earlier:
        earlier.setattr(policy, "now", lambda: (measured - timedelta(seconds=1)).isoformat(timespec="microseconds"))
        with pytest.raises(findings.Unavailable):
            _read(original)
    _queue(original)
    assert worker.process_one() and _read(original)["review_state"] == "reviewed"
    monkeypatch.setattr(policy, "now", lambda: measured.isoformat(timespec="microseconds"))
    with pytest.raises(findings.Unavailable):
        _read(original)


def test_qualification_route_is_historical_only_and_read_never_calls_it(original: dict) -> None:
    calls = []

    def infer(packet: dict, timeout: float) -> review_route.Completion:
        calls.append(packet["source"])
        return review_route.Completion(NEGATIVE, 940, 19)

    with review_route.qualification(_candidate(original, infer)):
        _queue(original)
        assert worker.process_one()
        measured = _read(original)
    assert measured["holds"] and measured["review_state"] == "reviewed"
    assert _read(original) == measured and calls == ["synthetic"]


@pytest.mark.parametrize(("table", "assignment"), [
    ("research_assessments", "packet_json='PRIVATE-ERROR'"),
    ("research_assessments", "created_at='2030-01-01T00:00:00.000000+00:00'"),
    ("research_evidence", "missing_reason='PRIVATE-ERROR' WHERE kind='preview'"),
    ("research_evidence", "missing_reason='PRIVATE-ERROR' WHERE kind='data_manifest'"),
    ("research_evidence", "reference='PRIVATE-ERROR' WHERE kind='declaration'"),
    ("research_review_reports", "body_json='{}'"),
    ("research_review_returns", "response_json='{}'"),
    ("research_objections", "claim='PRIVATE-ERROR'"),
    ("research_reviews", "model='PRIVATE-ERROR'"),
    ("research_reviews", "independence='PRIVATE-ERROR'"),
])
def test_unverified_history_disappears_without_a_snippet(original: dict, table: str, assignment: str) -> None:
    _queue(original)
    assert worker.process_one() and _read(original)["review_state"] == "reviewed"
    # Simulate a damaged restored profile in this disposable database.
    with db.get_db_immediate() as conn:
        conn.execute(f"DROP TRIGGER {table}_deny_UPDATE")
        conn.execute(f"UPDATE {table} SET {assignment}")
    with pytest.raises(findings.Unavailable) as exc:
        _read(original)
    assert "PRIVATE" not in str(exc.value)


def test_completed_work_and_settled_receipts_match_the_frozen_requests(original: dict) -> None:
    _queue(original)
    assert worker.process_one()
    expected = _read(original)
    assert expected["review_state"] == "reviewed"
    with db.get_db_immediate() as conn:
        exp = assessments.experiment(conn, _id(original))
        conn.execute("DROP TRIGGER research_reservation_immutable")
        call = conn.execute("SELECT * FROM research_reservations WHERE call_key LIKE 'review/%'").fetchone()
        receipt = {**json.loads(call["provider_receipt_json"]), "request_digest": "wrong-request"}
        # A consistent receipt and stored digest must still describe the original request.
        mutations = [
            ("UPDATE research_attempts SET status='failed' WHERE step='paired'", ()),
            ("UPDATE research_attempts SET role='other' WHERE step='paired'", ()),
            ("UPDATE research_reservations SET max_tokens=100 WHERE id=?", (call["id"],)),
            ("UPDATE research_reservations SET request_digest='bad' WHERE id=?", (call["id"],)),
            ("UPDATE research_reservations SET call_key='other' WHERE id=?", (call["id"],)),
            ("UPDATE research_reservations SET max_tokens=1 WHERE call_key LIKE '%/declaration/1'", ()),
            (
                """UPDATE research_reservations SET request_digest=?,provider_receipt_json=?,receipt_digest=?
                   WHERE id=?""",
                (receipt["request_digest"], repo.encode(receipt), repo.digest(receipt), call["id"]),
            ),
        ]
        for sql, args in mutations:
            conn.execute("SAVEPOINT damaged")
            assert conn.execute(sql, args).rowcount == 1
            with pytest.raises(findings.Unavailable):
                findings.project(conn, exp)
            conn.execute("ROLLBACK TO damaged")
            conn.execute("RELEASE damaged")
        assert findings.project(conn, exp) == expected


def test_malformed_plan_cannot_trigger_source_io(original: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(review_sources, "check", lambda *args: pytest.fail("Source opened before checking authority"))
    with db.get_db_immediate() as conn:
        conn.execute("DROP TRIGGER research_declaration_immutable")
        conn.execute("UPDATE research_experiments SET plan_json='[]'")
    with db.get_db() as conn, pytest.raises(findings.Unavailable):
        findings.verify_source(conn, assessments.experiment(conn, _id(original)))


def test_cannot_read_a_partial_disabled_or_other_operators_experiment(
    profile: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    planned = start()
    with pytest.raises(findings.Unavailable):
        _read(planned)
    assert worker.process_one()
    result = _read(planned)
    assert result["source"] == "synthetic" and result["conclusion"] == "contradicted"
    assert "synthetic" in json.dumps(result["limitations"])
    with monkeypatch.context() as disarmed:
        disarmed.setenv("FORVEN_RESEARCH_PHASE2", "0")
        with pytest.raises(findings.Unavailable):
            _read(planned)
    with db.get_db() as reader:
        old = assessments.experiment(reader, _id(planned))
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE research_missions SET owner='another'")
    with db.get_db() as reader, pytest.raises(findings.Unavailable):
        findings.project(reader, old)


def test_local_history_rechecks_permissions_and_source_outside_the_writer(
    favorable_lake: None, recorded: str, monkeypatch: pytest.MonkeyPatch, lake_root: Path,
) -> None:
    mission = start(source="local", strategy_id=recorded)
    assert worker.process_one()
    result = _read(mission)
    assert result["subject"] == "strategy" and result["conclusion"] == "supported_in_scope"
    report = queries.detail(mission["id"])["experiments"][0]["report"]
    for name in ("proposed", "control"):
        assert f"{report[name]['trades']} closed trades" in result["summary"]
    assert f"{report['difference_pp']:+g} percentage points" in result["summary"]
    assert "BTC/USDT" in result["scope"] and "funding" in result["scope"]
    assert not any(field in json.dumps(result) for field in (
        "private-reference", "Persuasive", "Archived operator", "HAT-", "2026-01-01", "protected_cutoff",
    ))
    with db.get_db() as reader:
        reader.execute("BEGIN")
        body, stamp = findings.verify_source(reader, assessments.experiment(reader, _id(mission)))
    assert stamp.stamp and body == result

    def verify(conn: sqlite3.Connection) -> dict:
        return findings.project(conn, assessments.experiment(conn, _id(mission)), source=stamp)

    with monkeypatch.context() as writer:
        writer.setattr(experiments, "load_inputs", lambda *args: pytest.fail("Candle load during writer"))
        with db.get_db_immediate() as conn:
            assert verify(conn) == result
        (lake_root / "ohlcv/BTC-USDT/4h.parquet").touch()
        with db.get_db_immediate() as conn, pytest.raises(findings.Unavailable):
            verify(conn)
    db.kv_set("forven:settings", {"research_settings": {"external_benchmarking_enabled": False}})
    with pytest.raises(findings.Unavailable):
        _read(mission)
    assert scalar("SELECT COUNT(*) FROM agent_model_calls") == 1
    assert scalar("SELECT COUNT(*) FROM gauntlet_workflows") == 0


def test_inconclusive_preserves_open_valuation_separately_from_the_sample(
    favorable_lake: None, lake_root: Path,
) -> None:
    _selection(lake_root, 30)
    mission = start(source="local")
    assert worker.process_one()
    result = _read(mission)
    assert result["conclusion"] == "inconclusive"
    assert "29 closed trades and 1 still open" in result["summary"]
    assert any("30 closed trades" in item for item in result["limitations"])
    assert "The smaller sample had 29 closed trades, below the required 30." in result["limitations"]
    assert "Sample check was unavailable." not in result["limitations"]
    assert any("does not establish" in item for item in result["holds"])
