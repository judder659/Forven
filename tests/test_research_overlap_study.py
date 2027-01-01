"""One explicit grant exercises real local paired execution on a disposable data lake."""

from datetime import datetime
from pathlib import Path
import sqlite3

import pytest
from pydantic import ValidationError

from forven import db
from forven.research_missions import (
    coordination_schema, policy, portfolio, queries, research_pilot as pilot, research_policy as grants, worker,
)
from forven.research_missions.models import MissionError
from tests.mission_helpers import scalar
from tests.test_research_delegated_paper import (
    _cycle, _request, _row, at, book as book, enabled as enabled, isolated as isolated, profile as profile,
)
from tests.test_research_mission_handoff import (
    consumer_index as consumer_index, favorable_lake as favorable_lake, lake_root as lake_root,
)


def _grant(*, mode: str = "autonomous", **kwargs: object) -> grants.Change:
    return grants.Change(expected_version=0, mode=mode, grant={
        "scopes": ["paper_gap", "btc_overlap"], "expires_at": at(14),
        "concurrency": 1, "max_experiments": 2, "daily_tokens": 16, "weekly_tokens": 16, **kwargs,
    })


def test_unprompted_local_comparison(
    book: list[int], favorable_lake: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(policy, "now", lambda: at(book[0]))
    monkeypatch.setattr("forven.agent_spend.utc_now", lambda: datetime.fromisoformat(policy.now()))
    pilot.change(_grant())
    gap = _cycle()
    assert gap and _cycle() is None
    book[0] = 8
    key = _cycle()
    assert key and key != gap, pilot.overview()
    row = _row(key)
    assert row["source_id"] == gap and row["scope"] == "btc_overlap"
    assert row["state"] == "dispatched", row
    assert _cycle() is None
    assert worker.process_one(delegated_only=True, policy_version=1)
    assert _cycle() is None
    result = queries.detail(row["mission_id"])
    assert result["state"] == "completed", (result["reason"], result["summary"])
    assert result["source"] == "local"
    detail = pilot.detail(key)
    assert detail["outcome"] == "supported_in_scope", detail
    assert detail["parent_mission_id"] == _row(gap)["mission_id"]
    assert "independent review" in detail["reason"]
    assert detail["usage"]["tokens"] == 16
    assert pilot.status()["used_experiments"] == 2 and pilot.status()["active_experiments"] == 0
    assert scalar("SELECT count(*) FROM agent_tasks") == 1
    for table in ("research_handoffs", "idea_submissions", "gauntlet_workflows"):
        assert scalar(f"SELECT count(*) FROM {table}") == 0
    assert scalar("SELECT count(*) FROM strategies") == 3


def test_historical_paper_grant_only_reports_alternatives(book: list[int]) -> None:
    pilot.change(_grant(scopes=["paper_gap"]))
    gap = _cycle()
    book[0] = 8
    assert gap and _cycle() is None
    view = pilot.detail(gap)
    assert view["outcome"] == "persisted"
    report = view["alternatives"]
    assert len(report["windows"]) == len(report["options"]) == 3
    assert not any(row["review"] for row in report["options"])
    assert "Keep" in report["conclusion"]
    assert scalar("SELECT count(*) FROM agent_tasks") == 0


def test_local_study_requires_separate_assisted_acceptance(book: list[int]) -> None:
    pilot.change(_grant(mode="assisted"))
    gap = _cycle()
    assert gap
    pilot.decide(gap, _request(gap))
    book[0] = 8
    key = _cycle()
    assert key and _row(key)["state"] == "pending"
    assert scalar("SELECT count(*) FROM agent_tasks") == 0
    request = _request(key)
    pilot.change(grants.Change(expected_version=1, mode="stopped"))
    with pytest.raises(MissionError):
        pilot.decide(key, request)
    assert scalar("SELECT count(*) FROM agent_tasks") == 0


@pytest.mark.parametrize("terms", [
    {"scopes": ["btc_overlap"]}, {"scopes": ["btc_range_gap"]}, {"max_experiments": 1}, {"daily_tokens": 15},
])
def test_insufficient_grant_rejected(terms: dict) -> None:
    with pytest.raises(ValidationError):
        _grant(**terms)


def test_general_permission_is_not_an_executable_plan() -> None:
    pilot.change(_grant(scopes=["research"]))
    result = pilot.cycle(pilot.Cycle(expected_version=1))
    assert result["id"] is None and "no runnable study" in result["reason"]


@pytest.mark.parametrize("drift", [
    None,
    "ALTER TABLE research_grant_usage ADD COLUMN extra TEXT",
    "CREATE INDEX extra_index ON research_decisions(source_id)",
])
def test_upgrade_retains_parent_and_grant_history(book: list[int], tmp_path: Path, drift: str | None) -> None:
    pilot.change(_grant(scopes=["paper_gap"], mode="assisted"))
    key = _cycle()
    assert key
    pilot.decide(key, _request(key))
    with db.get_db() as conn, sqlite3.connect(tmp_path / "previous.db") as old:
        tables = ("research_decisions", "research_decision_events", "research_mandates",
                  "research_acceptance_receipts", "research_grant_usage")
        old.execute("PRAGMA foreign_keys=ON")
        for table in ("research_policy_versions", "research_missions", *tables):
            sql = conn.execute("SELECT sql FROM sqlite_master WHERE name=?", (table,)).fetchone()[0]
            old.execute(sql.replace(",'btc_overlap'", ""))
            for row in conn.execute(f"SELECT * FROM {table}"):
                old.execute(f"INSERT INTO {table} VALUES ({','.join('?' for _ in row)})", tuple(row))
        if drift:
            old.execute(drift)
        before = {t: old.execute(f"SELECT * FROM {t}").fetchall() for t in tables}
        assert all(before.values())
        if drift:
            schema = old.execute("SELECT name,sql FROM sqlite_master ORDER BY name").fetchall()
            with pytest.raises(sqlite3.IntegrityError, match="Unexpected"):
                coordination_schema.extend_scopes(old)
            assert schema == old.execute("SELECT name,sql FROM sqlite_master ORDER BY name").fetchall()
            assert not old.execute("SELECT name FROM sqlite_temp_master WHERE name LIKE 'saved_%'").fetchall()
            assert before == {t: old.execute(f"SELECT * FROM {t}").fetchall() for t in tables}
            assert not old.execute("PRAGMA foreign_key_check").fetchall()
            return
        coordination_schema.extend_scopes(old)
        coordination_schema.extend_scopes(old)
        assert not old.execute("PRAGMA foreign_key_check").fetchall()
        for name in tables:
            assert before[name] == old.execute(f"SELECT * FROM {name}").fetchall()
            with pytest.raises(sqlite3.IntegrityError):
                old.execute(f"DELETE FROM {name}")


def test_changed_paper_evidence_stops_before_comparison(book: list[int]) -> None:
    pilot.change(_grant())
    assert _cycle()
    book[0] = 8
    key = _cycle()
    assert key
    with db.get_db_immediate() as conn:
        conn.execute("DELETE FROM trades WHERE opened_at>=? AND opened_at<?", (at(1), at(2)))
    assert worker.process_one(delegated_only=True, policy_version=1)
    assert _cycle() is None
    assert pilot.detail(key)["outcome"] == "unverified"
    assert scalar("SELECT count(*) FROM agent_model_calls") == 0
    assert scalar("SELECT count(*) FROM research_evidence WHERE kind='preview'") == 0


def test_missing_local_data_never_falls_back_to_synthetic(book: list[int], lake_root: Path) -> None:
    pilot.change(_grant())
    assert _cycle()
    book[0] = 8
    key = _cycle()
    assert key
    assert worker.process_one(delegated_only=True, policy_version=1)
    assert _cycle() is None
    assert _row(key)["state"] == "held"
    assert scalar("SELECT count(*) FROM research_evidence WHERE kind='preview'") == 0
    assert scalar("SELECT count(*) FROM agent_model_calls") == 0
    assert scalar("SELECT count(*) FROM strategies") == 3


@pytest.mark.parametrize("edge", ["send", "publication"])
def test_correction_between_read_and_write(
    book: list[int], favorable_lake: None, monkeypatch: pytest.MonkeyPatch, edge: str,
) -> None:
    from forven.research_missions import overlap_study

    monkeypatch.setattr(policy, "now", lambda: at(book[0]))
    monkeypatch.setattr("forven.agent_spend.utc_now", lambda: datetime.fromisoformat(policy.now()))
    pilot.change(_grant())
    parent = _cycle()
    book[0] = 8
    key = _cycle()
    assert key and parent
    verified = overlap_study.verify_worker_input
    boundaries = iter(("send", "publication"))
    changed = False

    def correct_after_read(conn: sqlite3.Connection, mission_id: str) -> None:
        nonlocal changed
        verified(conn, mission_id)
        if next(boundaries) == edge:
            with db.get_db_immediate() as writer:
                writer.execute("UPDATE trades SET net_pnl_pct=NULL WHERE opened_at<?", (at(0),))
            changed = True

    monkeypatch.setattr(overlap_study, "verify_worker_input", correct_after_read)
    assert worker.process_one(delegated_only=True, policy_version=1)
    assert changed
    assert _cycle() is None
    assert pilot.detail(parent)["outcome"] == pilot.detail(key)["outcome"] == "unverified"
    assert scalar("SELECT count(*) FROM agent_model_calls") == int(edge == "publication")
    assert scalar("SELECT count(*) FROM research_experiments WHERE report_json IS NOT NULL") == 0


@pytest.mark.parametrize("requested,permitted", [
    ("btc_range_gap", True), ("btc_overlap", False),
])
def test_range_gap_needs_its_own_authority(
    book: list[int], favorable_lake: None, monkeypatch: pytest.MonkeyPatch, requested: str, permitted: bool,
) -> None:
    from tests.test_research_range_gap import seed_range_gap

    monkeypatch.setattr(policy, "now", lambda: at(book[0]))
    monkeypatch.setattr("forven.agent_spend.utc_now", lambda: datetime.fromisoformat(policy.now()))
    with db.get_db_immediate() as conn:
        seed_range_gap(conn)
    pilot.change(_grant(scopes=["paper_gap", requested]))
    parent = _cycle()
    assert parent
    book[0] = 7
    assert _cycle() is None and scalar("SELECT count(*) FROM agent_tasks") == 0
    book[0] = 8
    child = _cycle()
    assert pilot.detail(parent)["outcome"] == "persisted"
    if not permitted:
        assert not child and scalar("SELECT count(*) FROM agent_tasks") == 0
        return
    assert child and _row(child)["scope"] == requested
    assert _row(child)["source_id"] == parent
    assert worker.process_one(delegated_only=True, policy_version=1)
    assert _cycle() is None
    result = pilot.detail(child)
    assert result["outcome"] == "supported_in_scope", result
    assert result["candidate"]["parent_mission_id"] == _row(parent)["mission_id"]
    assert result["candidate"]["can_submit"] is False
    assert result["usage"]["tokens"] == 16 and result["usage"]["cost_microusd"] == 0
    assert scalar("SELECT count(*) FROM agent_tasks") == 1
    assert scalar("SELECT count(*) FROM idea_submissions") == 0
    assert scalar("SELECT count(*) FROM gauntlet_workflows") == 0


def test_range_permission_never_substitutes_for_overlap(book: list[int]) -> None:
    pilot.change(_grant(scopes=["paper_gap", "btc_range_gap"]))
    parent = _cycle()
    book[0] = 8
    assert parent and _cycle() is None
    assert pilot.detail(parent)["outcome"] == "persisted"
    assert scalar("SELECT count(*) FROM agent_tasks") == 0


@pytest.mark.parametrize("mode", ["assisted", "autonomous"])
def test_granted_overlap_precedes_other_issues_and_preserves_follow_up(book: list[int], mode: str) -> None:
    with db.get_db_immediate() as conn:
        conn.execute("""
            UPDATE scanner_signal_results SET metrics_json=json_set(metrics_json,
              '$.btc_scan_regime',CASE WHEN strftime('%H',ts) IN ('06','18') THEN 'RANGE_BOUND' ELSE 'TREND_UP' END,
              '$.btc_scan_confidence',0.8,'$.btc_scan_close',CAST(strftime('%s',ts) AS INTEGER),
              '$.outcome',CASE WHEN executed=1 THEN 'executed' ELSE 'no_action' END)
            WHERE symbol='BTC'
        """)
    pilot.change(_grant(mode=mode, scopes=["paper_gap", "btc_overlap", "synthetic"], concurrency=2))
    parent = _cycle()
    assert parent and _cycle() is None
    assert any(p["issue"]["key"] == "gap:BTC:RANGE_BOUND" for p in portfolio.list_proposals()["items"])
    if mode == "assisted":
        pilot.decide(parent, _request(parent))
    assert _row(parent)["state"] == "dispatched"
    assert _cycle() is None
    book[0] = 8
    child = _cycle()
    assert child and _row(child)["scope"] == "btc_overlap" and _row(child)["source_id"] == parent
    assert _cycle() is None
    if mode == "assisted":
        pilot.decide(child, _request(child, action="reject"))
        assert _row(_cycle())["scope"] == "synthetic"
