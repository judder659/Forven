"""Offline coordination decisions must remain verifiable at the time of reading."""

from datetime import datetime, timedelta

from fastapi.testclient import TestClient
import pytest

from forven import db
from forven.research_missions import (
    experiments, policy, research_pilot as pilot, research_reports, settings_study, worker,
)
from tests.mission_helpers import scalar
from tests.mission_paper_helpers import seed_book
from tests.test_research_delegated_paper import _change, _cycle, at
from tests.test_research_delegation import active as active, client as client, cycle, issue, paper as paper


@pytest.fixture
def finished(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> str:
    issue(client, "autonomous")
    key = cycle(client)["id"]
    assert key and worker.process_one(delegated_only=True)
    assert not cycle(client)["id"]

    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("Reading a saved report must never execute a new experiment.")

    monkeypatch.setattr(experiments, "execute", forbidden)
    monkeypatch.setattr(settings_study, "_invoke", forbidden)
    monkeypatch.setattr("forven.strategies.backtest.backtest_strategy", forbidden)
    return key


def test_verified_cohort_reads_saved_measurements_only(finished: str) -> None:
    detail = pilot.detail(finished)
    page = pilot.overview()
    assert page["allowance"]["remaining"] == {
        "daily_tokens": 0, "weekly_tokens": 0, "daily_microusd": 0, "weekly_microusd": 0,
    }
    summary = page["week"]
    assert detail["state"] == "completed"
    assert detail["outcome"] == scalar("SELECT conclusion FROM research_experiments")
    assert summary["completed"] == summary["verified"] + summary["inconclusive"] == 1
    assert summary["unverified"] == summary["receipt_holds"] == summary["unresolved"] == 0
    assert summary["tokens"] == 16 and summary["settled_microusd"] == 0
    assert not summary["truncated"] and not detail["receipt_hold"]
    assert detail["setting_diff"] is None
    contributions = summary["contributions"]
    assert contributions["covered"] == 1 and contributions["unattributed"] == 0
    assert not contributions["truncated"]
    group, = contributions["items"]
    assert group["sources"] == [{"decision_id": finished, "brain_id": detail["brain_id"]}]
    assert group["assignments"] == group["attempts"] == group["completed"] == group["calls"] == 1
    assert group["pending"] == group["unresolved"] == group["failed_attempts"] == 0
    assert group["verified"] == summary["verified"] and group["inconclusive"] == summary["inconclusive"]
    assert group["negative"] == int(detail["outcome"] == "contradicted")
    assert group["route"] == "local_fixture" and group["model"] == "directed-rule-v1"
    assert group["settled_microusd"] == 0


def test_worker_history_survives_replacement_and_verifies_once(
    finished: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = pilot.detail(finished)["plan"]["worker"]
    with db.get_db_immediate() as conn:
        conn.execute("""INSERT OR REPLACE INTO agents(id,name,role,enabled,instructions)
                        VALUES('simulation-agent','New','Replacement',1,'private text')""")
    calls = []
    compare = research_reports.comparison

    def checked(*args: object) -> tuple[str, bool]:
        calls.append(True)
        return compare(*args)

    monkeypatch.setattr(research_reports, "comparison", checked)
    report = pilot.overview()
    group, = report["week"]["contributions"]["items"]
    assert all(group[k] == v for k, v in original.items())
    current = next(w for w in report["comparison"]["candidates"] if w["agent_id"] == group["agent_id"])
    assert current["identity"] != group["identity"]
    assert len(calls) == 1
    assert "private text" not in str(group) and "alternatives" not in group


def test_missing_assignment_cannot_credit_planned_worker(finished: str) -> None:
    with db.get_db_immediate() as conn:
        conn.execute("DROP TRIGGER research_worker_assignments_deny_DELETE")
        conn.execute("DELETE FROM research_worker_assignments")
    report = pilot.overview()["week"]
    assert report["started"] == 1
    assert report["contributions"] == {"items": [], "covered": 0, "unattributed": 1, "truncated": False}


def test_queued_work_never_claims_an_actual_route(client: TestClient) -> None:
    issue(client, "autonomous")
    assert cycle(client)["id"]
    group, = pilot.overview()["week"]["contributions"]["items"]
    assert group["pending"] == group["attempts"] == group["assignments"] == 1
    assert group["verified"] == group["completed"] == group["calls"] == 0
    assert group["route"] is group["model"] is None


def test_observer_has_no_model_attempt_and_matures_outside_admission_cohort(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(policy, "now", lambda: at(0))
    with db.get_db_immediate() as conn:
        seed_book(conn, at(21), windows=6)
        conn.execute("""INSERT OR REPLACE INTO agents(id,name,role,enabled)
                        VALUES('quant-researcher','Analyst','Research',1)""")
    _change()
    assert _cycle()
    group, = pilot.overview()["week"]["contributions"]["items"]
    assert group["operation"] == "research" and group["scope"] == "paper_gap"
    assert group["assignments"] == group["pending"] == 1
    assert group["attempts"] == group["calls"] == group["completed"] == 0
    assert group["route"] is group["model"] is None
    monkeypatch.setattr(policy, "now", lambda: at(8))
    assert not _cycle()
    week = pilot.overview()["week"]
    assert week["forward"]["persisted"] == 1
    assert not week["contributions"]["items"]


@pytest.mark.parametrize("source", ["preview", "rule", "call", "reservation"])
def test_loss_withdraws_credit_without_mutating_history(
    finished: str, monkeypatch: pytest.MonkeyPatch, source: str,
) -> None:
    with db.get_db_immediate() as conn:
        if source == "preview":
            conn.execute("DROP TRIGGER research_evidence_deny_DELETE")
            conn.execute("DELETE FROM research_evidence WHERE rowid=(SELECT rowid FROM research_evidence WHERE kind='preview' LIMIT 1)")
        elif source == "rule":
            monkeypatch.setattr(experiments, "rule_digest", lambda: "1" * 64)
        elif source == "call":
            conn.execute("DELETE FROM agent_model_calls")
        else:
            conn.execute("DELETE FROM research_reservations")
    report = pilot.overview()
    detail = pilot.detail(finished)
    week = report["week"]
    assert detail["state"] == "completed" and detail["outcome"] in ("stale", "unverified")
    assert report["items"][0]["outcome"] == detail["outcome"]
    assert week["completed"] == week["unverified"] == 1
    assert week["verified"] == week["inconclusive"] == 0
    group, = week["contributions"]["items"]
    assert group["unverified"] == 1 and group["verified"] == group["negative"] == 0
    if source in ("call", "reservation"):
        assert report["allowance"]["remaining"] is None and report["allowance"]["hold"]
        assert group["route"] is group["model"] is group["settled_microusd"] is None
        assert group["unresolved"] == 1
        assert detail["usage"] is None and detail["receipt_hold"]
        assert week["tokens"] is None and week["settled_microusd"] is None
        assert week["unresolved"] == week["receipt_holds"] == 1
    else:
        assert detail["usage"]["tokens"] == week["tokens"] == 16
    assert scalar("SELECT COUNT(*) FROM research_decisions") == 1


def test_week_excludes_future_decisions_and_costs(finished: str, monkeypatch: pytest.MonkeyPatch) -> None:
    yesterday = (datetime.fromisoformat(policy.now()) - timedelta(days=1)).isoformat(timespec="microseconds")
    monkeypatch.setattr(policy, "now", lambda: yesterday)
    week = pilot.overview()["week"]
    assert week["decisions"] == week["completed"] == week["tokens"] == week["verified"] == 0
    assert week["unverified"] == week["inconclusive"] == 0
    assert not week["contributions"]["items"]


def test_partial_report_never_claims_complete_cost(finished: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(research_reports, "MAX_CHECKS", 0)
    week = pilot.overview()["week"]
    assert week["truncated"] and week["verified"] == 0 and week["settled_microusd"] is None
    assert week["contributions"] == {"items": [], "covered": 0, "unattributed": 0, "truncated": True}


def test_stale_setting_diff_never_writes_the_recommendation() -> None:
    db.kv_set("forven:settings", {"research_settings": {"strategy_creation_max_in_flight": 2}})
    before = research_reports.setting_diff("contradicted")
    assert before["current"] == before["baseline"] == 2 and before["variant"] == 4
    assert not before["stale"]
    db.kv_set("forven:settings", {"research_settings": {"strategy_creation_max_in_flight": 3}})
    after = research_reports.setting_diff("contradicted")
    assert after["current"] == 3 and after["stale"]
    assert db.kv_get("forven:settings") == {"research_settings": {"strategy_creation_max_in_flight": 3}}
