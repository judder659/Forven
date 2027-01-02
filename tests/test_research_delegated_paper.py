"""Two actual disposable paper windows, one decision and a separate forward week."""

from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3

import pytest

from forven import db, system_pause
from forven.research_missions import (
    assignments, mandates, paper_observation, portfolio, queries, research_pilot as pilot, research_policy as grants,
)
from forven.research_missions.models import MissionError
from tests.mission_helpers import act, scalar
from tests.mission_paper_helpers import A, B
from tests.test_research_portfolio_proposals import (
    at, book as book, isolated as isolated, profile as profile,
)


@pytest.fixture(autouse=True)
def enabled(book: list[int], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORVEN_RESEARCH_PHASE4_SHADOW", "1")
    monkeypatch.setenv("FORVEN_RESEARCH_PHASE4", "1")
    system_pause.set_system_mode("auto")
    with db.get_db_immediate() as conn:
        conn.execute("""
            INSERT OR REPLACE INTO agents(id,name,role,enabled) VALUES('quant-researcher','Renamed','Analyst',1)
        """)


def _change(mode: str = "autonomous", *, version: int = 0, expires: int = 14) -> dict:
    grant = {"scopes": ["paper_gap"], "expires_at": at(expires), "concurrency": 1, "max_experiments": 2}
    return pilot.change(grants.Change(expected_version=version, mode=mode,
                                      grant=None if mode in ("stopped", "directed") else grant))


def _cycle(version: int = 1) -> str | None:
    return pilot.cycle(pilot.Cycle(expected_version=version))["id"]


def _row(key: str) -> dict:
    with db.get_db() as conn:
        return dict(conn.execute(mandates.CURRENT + " AND d.id=?", (key,)).fetchone())


def _states(key: str) -> list[str]:
    with db.get_db() as conn:
        return [r[0] for r in conn.execute("""
            SELECT state FROM research_decision_events WHERE decision_id=? ORDER BY version
        """, (key,))]


def _request(key: str, **changes: object) -> pilot.Decision:
    current = _row(key)
    return pilot.Decision.model_validate({"expected_version": current["version"],
                                          "policy_version": current["policy_version"],
                                          "evidence_digest": current["evidence_digest"],
                                          "action": "accept", **changes})


def _protected() -> dict:
    tables = ("strategies", "strategy_events", "trades", "scanner_signal_results", "agent_tasks", "agent_model_calls",
              "agent_call_reservations", "research_reservations", "research_planning_calls", "approvals", "kv",
              "scheduler_jobs", "research_experiments", "research_attempts")
    with db.get_db() as conn:
        return {table: [tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")] for table in tables}


def _custom() -> str:
    with db.get_db_immediate() as conn:
        conn.execute("""
            INSERT OR REPLACE INTO agents(id,name,role,enabled) VALUES('paper-analyst','Analyst','Research',1)
        """)
        return conn.execute("SELECT identity FROM research_worker_identities WHERE agent_id='paper-analyst'").fetchone()[0]


def test_unprompted_comparison_measures_only_the_frozen_week(book: list[int]) -> None:
    before = _protected()
    grant = _change()
    key = _cycle()
    assert key and _states(key) == ["pending", "accepted", "dispatched"]
    row = _row(key)
    assert row["mode"] == "autonomous" and row["grant_id"] == grant["grant_id"] and row["scope"] == "paper_gap"
    assert scalar("SELECT COUNT(*) FROM research_portfolio_observations") == 2
    link = queries.detail(row["mission_id"])
    assert link["initiator"] == "autonomous" and link["state"] == "active"
    assert link["subject"] == "portfolio" and link["proposal_id"] == row["source_id"]
    proposal, = portfolio.list_proposals()["items"]
    assert proposal["issue"]["key"] == f"overlap:{A}:{B}"
    assert proposal["follow_up"] == "unresolved" and not proposal["follow_up_id"]
    with db.get_db() as conn:
        owner = assignments.snapshot(conn, key)
        assert owner["agent_id"] == "quant-researcher" and owner["task_id"] is None
        assert owner["evidence_digest"] == proposal["evidence_digest"] == row["evidence_digest"]
        assert grants.status(conn)["active_experiments"] == 1
        assert grants.usage(conn) == {"tokens": 0, "microusd": 0}
    assert _cycle() is None
    book[0] = 7
    assert _cycle() is None
    assert scalar("SELECT COUNT(*) FROM research_proposal_outcomes") == 0
    book[0] = 8
    assert _cycle() is None and _cycle() is None
    assert _states(key) == ["pending", "accepted", "dispatched", "completed"]
    assert queries.detail(link["id"])["state"] == "completed"
    result, = portfolio.list_proposals()["items"]
    assert result["follow_up"] == "persisted"
    follow_up = portfolio.observation(result["follow_up_id"])
    assert follow_up["start"] == at(1) and follow_up["end"] == at(8)
    assert follow_up["metrics"]["trades"] == 42
    assert scalar("SELECT COUNT(*) FROM research_missions") == 1
    assert scalar("SELECT COUNT(*) FROM research_proposal_outcomes") == 1
    assert scalar("SELECT COUNT(*) FROM research_decisions") == 1
    with db.get_db() as conn:
        original = assignments.snapshot(conn, key)
        assert original["identity"] == owner["identity"] and original["ended_at"] == at(8)
        status = grants.status(conn)
        assert status["used_experiments"] == 1 and status["active_experiments"] == 0
    assert _protected() == before


def test_two_assisted_accepts_one_local_effect() -> None:
    _change("assisted")
    key = _cycle()
    assert key and _states(key) == ["pending"]
    assert _cycle() is None and scalar("SELECT COUNT(*) FROM research_missions") == 0
    request = _request(key)
    for changed in ({"expected_version": 2}, {"evidence_digest": "0" * 64}, {"policy_version": 2}):
        with pytest.raises(MissionError):
            pilot.decide(key, _request(key, **changed))
    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(lambda _: pilot.decide(key, request), range(2))
    assert first == second
    assert _states(key) == ["pending", "accepted", "dispatched"]
    assert scalar("SELECT initiator FROM research_missions") == "assisted"
    for table in ("research_missions", "research_grant_usage", "research_worker_assignments",
                  "research_acceptance_receipts"):
        assert scalar(f"SELECT COUNT(*) FROM {table}") == 1
    _change("stopped", version=1)
    assert pilot.decide(key, request) == first
    assert _row(key)["state"] == "stopped"
    assert scalar("SELECT state FROM research_missions") == "cancelled"
    with pytest.raises(MissionError):
        pilot.decide(key, _request(key, action="reject"))


@pytest.mark.parametrize("change", ["evidence", "worker", "grant", "expiry", "system"])
def test_stale_approval_does_not_consume_the_allowance(book: list[int], change: str) -> None:
    _change("assisted")
    key = _cycle()
    request = _request(key)
    if change == "evidence":
        with db.get_db_immediate() as conn:
            conn.execute("UPDATE trades SET net_pnl_pct=NULL WHERE strategy_id=?", (A,))
    elif change == "worker":
        with db.get_db_immediate() as conn:
            conn.execute("UPDATE agents SET enabled=0 WHERE id='quant-researcher'")
    elif change == "grant":
        _change("assisted", version=1)
    elif change == "system":
        system_pause.set_system_mode("semi_auto")
    else:
        book[0] = 1
    with pytest.raises(MissionError):
        pilot.decide(key, request)
    assert "accepted" not in _states(key)
    assert scalar("SELECT COUNT(*) FROM research_missions") == 0
    assert scalar("SELECT COUNT(*) FROM research_grant_usage") == 0
    assert scalar("SELECT COUNT(*) FROM research_acceptance_receipts") == 0


def test_custom_worker_identity_does_not_follow_reused_id(book: list[int]) -> None:
    _change()
    identity = _custom()
    pilot.bind("paper-analyst", pilot.Binding(identity=identity, expected_version=0, enabled=True, preference=1))
    key = _cycle()
    assert _row(key)["state"] == "dispatched"
    assert json.loads(_row(key)["content_json"])["worker"]["identity"] == identity
    replacement = _custom()
    assert replacement != identity
    book[0] = 8
    assert _cycle() is None
    assert _row(key)["state"] == "stopped"
    assert scalar("SELECT COUNT(*) FROM research_proposal_outcomes") == 0
    with db.get_db() as conn:
        owner = assignments.snapshot(conn, key)
        assert owner["identity"] == identity and owner["ended_at"] == at(8)
        assert grants.status(conn)["active_experiments"] == 0


def test_short_grant_prevents_impossible_offer() -> None:
    _change(expires=8)
    result = pilot.cycle(pilot.Cycle(expected_version=1))
    assert not result["id"] and "complete forward week" in result["reason"]
    assert scalar("SELECT COUNT(*) FROM research_decisions") == 0
    assert scalar("SELECT COUNT(*) FROM research_grant_usage") == 0
    assert scalar("SELECT COUNT(*) FROM research_missions") == 0
    assert scalar("SELECT COUNT(*) FROM research_worker_assignments") == 0
    assert _cycle() is None


def test_expired_policy_stops_without_recording_a_forward_outcome(book: list[int]) -> None:
    _change(expires=9)
    key = _cycle()
    assert _row(key)["state"] == "dispatched"
    book[0] = 9
    assert _cycle() is None and _row(key)["state"] == "stopped"
    assert scalar("SELECT COUNT(*) FROM research_proposal_outcomes") == 0
    assert scalar("SELECT COUNT(*) FROM research_grant_usage WHERE released_at IS NULL") == 0


def test_operator_cannot_finish_an_expired_delegation_before_the_next_cycle(book: list[int]) -> None:
    _change(expires=9)
    key = _cycle()
    book[0] = 9
    mission = queries.detail(_row(key)["mission_id"])
    with pytest.raises(MissionError):
        act(mission, "close", reason="The delegated scope has expired.")
    assert scalar("SELECT COUNT(*) FROM research_proposal_outcomes") == 0


def test_elapsed_mission_deadline_releases_the_slot_before_grant_expiry(book: list[int]) -> None:
    _change(expires=21)
    key = _cycle()
    book[0] = 15
    assert _cycle() is None
    assert _row(key)["state"] == "stopped"
    assert scalar("SELECT COUNT(*) FROM research_proposal_outcomes") == 0
    assert scalar("SELECT COUNT(*) FROM research_grant_usage WHERE released_at IS NULL") == 0


def test_changed_baseline_cannot_stall_unrelated_new_cycles(book: list[int]) -> None:
    _change()
    key = _cycle()
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE trades SET net_pnl_pct=NULL WHERE strategy_id=? AND opened_at<?", (A, at(0)))
    book[0] = 8
    assert _cycle() is None
    assert _row(key)["state"] in {"held", "stopped"}
    assert scalar("SELECT COUNT(*) FROM research_proposal_outcomes") == 0
    assert scalar("SELECT COUNT(*) FROM research_grant_usage WHERE released_at IS NULL") == 0


def test_reject_does_not_prompt_again_for_overlapping_windows(book: list[int]) -> None:
    _change("assisted", expires=25)
    key = _cycle()
    request = _request(key, action="reject")
    response = pilot.decide(key, request)
    assert response["state"] == "rejected" and pilot.decide(key, request) == response
    for day in (0, 1, 14):
        book[0] = day
        assert _cycle() is None
    assert scalar("SELECT COUNT(*) FROM research_decisions") == 1
    assert scalar("SELECT COUNT(*) FROM research_grant_usage") == 0
    book[0] = 15
    newer = _cycle()
    assert newer and newer != key
    assert _row(newer)["evidence_digest"] != _row(key)["evidence_digest"]


def test_incomplete_forward_week_is_unresolved_and_withdraws_when_later_corrected(book: list[int]) -> None:
    _change()
    key = _cycle()
    assert pilot.detail(key)["outcome"] == "active"
    with db.get_db_immediate() as conn:
        conn.execute("DELETE FROM trades WHERE opened_at>?", (at(1),))
    book[0] = 8
    assert _cycle() is None
    detail = pilot.detail(key)
    assert detail["state"] == "completed" and detail["outcome"] == "unresolved"
    assert detail["usage"]["cost_microusd"] == detail["usage"]["tokens"] == 0
    assert pilot.overview()["items"][0]["outcome"] == "unresolved"
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE trades SET net_pnl_pct=NULL WHERE strategy_id=?", (A,))
    assert pilot.detail(key)["outcome"] == "unverified"
    assert pilot.overview()["items"][0]["outcome"] == "unverified"
    assert scalar("SELECT COUNT(*) FROM research_proposal_outcomes") == 1


def test_approval_revalidates_the_assigned_identity_even_if_the_same_name_is_recreated() -> None:
    _change("assisted")
    original = _custom()
    pilot.bind("paper-analyst", pilot.Binding(identity=original, expected_version=0, enabled=True, preference=1))
    key = _cycle()
    request = _request(key)
    assert pilot.detail(key)["actionable"]
    replacement = _custom()
    pilot.bind("paper-analyst", pilot.Binding(identity=replacement, expected_version=0, enabled=True, preference=1))
    assert not pilot.detail(key)["actionable"]
    with pytest.raises(MissionError):
        pilot.decide(key, request)
    assert _states(key) == ["pending"]
    assert scalar("SELECT COUNT(*) FROM research_missions") == 0


def test_a_directed_draft_cannot_replay_a_delegated_start() -> None:
    _change()
    row = _row(_cycle())
    with pytest.raises(MissionError):
        portfolio.decide(row["source_id"], portfolio.Decision(expected_version=row["source_version"],
                          evidence_digest=row["evidence_digest"], action="draft"))


def test_stale_decline_cannot_suppress_a_newer_revision() -> None:
    _change("assisted")
    key = _cycle()
    row = _row(key)
    portfolio.decide(row["source_id"], portfolio.Decision(expected_version=row["source_version"],
                     evidence_digest=row["evidence_digest"], action="draft"))
    with pytest.raises(MissionError):
        pilot.decide(key, _request(key, action="reject"))
    assert _states(key) == ["pending"]


def test_restored_tool_permission_does_not_restore_prior_assignment() -> None:
    _change()
    key = _cycle()
    with db.get_db_immediate() as conn:
        conn.execute("""INSERT INTO agent_toolset_overrides(agent_id,context,tool_name,enabled)
                        VALUES('quant-researcher','research','category:research',0)""")
        conn.execute("DELETE FROM agent_toolset_overrides WHERE agent_id='quant-researcher'")
    assert _cycle() is None
    assert _row(key)["state"] == "stopped"


def test_repeated_gap_precedes_demo_without_exposing_evidence_or_spending_twice() -> None:
    pilot.change(grants.Change(expected_version=0, mode="assisted", grant={
        "scopes": ["synthetic", "paper_gap"], "expires_at": at(14), "concurrency": 1, "max_experiments": 1,
        "daily_tokens": 16, "weekly_tokens": 16,
    }))
    key = _cycle()
    assert key and _row(key)["scope"] == "paper_gap"
    history = json.loads(scalar("SELECT decision_json FROM brain_decisions WHERE id=?", _row(key)["brain_id"]))
    assert history["considered"] == [
        {"scope": "paper_gap", "result": "selected"}, {"scope": "synthetic", "result": "deferred"},
    ]
    assert _row(key)["evidence_digest"] not in json.dumps(history)
    assert pilot.decide(key, _request(key))["state"] == "dispatched"
    assert _cycle() is None
    assert scalar("SELECT COUNT(*) FROM research_grant_usage") == 1


def test_foreground_runner_follows_a_gap_across_restart_without_prompting(
    book: list[int], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One grant, competing scopes, no per-mission commands, then a real SQLite reopen."""
    from forven.research_missions import research_runner

    monkeypatch.setenv("FORVEN_RESEARCH_RUNNER", "1")
    monkeypatch.setenv("FORVEN_BACKTEST_PROCESS_ISOLATION", "0")
    monkeypatch.setattr("socket.socket.connect", lambda *args: pytest.fail("Unexpected network access"))
    pilot.change(grants.Change(expected_version=0, mode="autonomous", grant={
        "scopes": ["synthetic", "paper_gap", "queue_replay"], "expires_at": at(14),
        "concurrency": 2, "max_experiments": 2, "daily_tokens": 16, "weekly_tokens": 16,
    }))
    assert research_runner.tick() == "completed"
    first = pilot.overview()["items"]
    assert len(first) == 1 and first[0]["scope"] == "paper_gap" and first[0]["state"] == "dispatched"
    for day in range(1, 9):
        book[0] = day
        if day == 4:
            db.init_db()
        assert research_runner.tick() == "completed"
        assert research_runner.tick() == "waiting"
        if day < 8:
            assert not scalar("SELECT COUNT(*) FROM research_proposal_outcomes")
    report = pilot.overview()
    assert {r["scope"]: r["state"] for r in report["items"]} == {
        "paper_gap": "completed", "synthetic": "completed",
    }
    assert report["policy"]["active_experiments"] == 0 and report["policy"]["used_experiments"] == 2
    assert report["week"]["forward"]["persisted"] == 1
    assert report["planning"]["attempts"] == 0 and report["week"]["tokens"] == 16
    assert scalar("SELECT COUNT(*) FROM research_proposal_outcomes") == 1
    assert scalar("SELECT COUNT(*) FROM research_reservations") == 1
    assert scalar("SELECT COUNT(*) FROM research_decisions") == 2
    assert scalar("SELECT COUNT(*) FROM research_acceptance_receipts") == 0
    assert scalar("SELECT COUNT(*) FROM gauntlet_workflows") == 0


def _outage(monkeypatch: pytest.MonkeyPatch, day: int) -> None:
    original = paper_observation.observe

    def unavailable(conn: sqlite3.Connection, end: str) -> dict:
        if end == at(day):
            raise sqlite3.OperationalError("temporary observation read failure")
        return original(conn, end)

    monkeypatch.setattr(paper_observation, "observe", unavailable)


@pytest.mark.parametrize("failure_day", [0, 8])
def test_unavailable_paper_data_retries_the_original_week_only(
    book: list[int], monkeypatch: pytest.MonkeyPatch, failure_day: int,
) -> None:
    _change()
    key = _cycle()
    book[0] = 8 if failure_day else 1
    with monkeypatch.context() as fault:
        _outage(fault, failure_day)
        assert _cycle() is None
        row = _row(key)
        assert row["state"] == "dispatched" and "unavailable" in row["reason"]
        mission = queries.detail(row["mission_id"])
        assert mission["state"] == "active" and mission["allowed_actions"] == ["cancel"]
        assert "unavailable" in mission["next_action"]
        assert pilot.status()["active_experiments"] == 1
        assert scalar("SELECT COUNT(*) FROM research_proposal_outcomes") == 0
    db.init_db()
    book[0] = 9
    assert _cycle() is None and _cycle() is None
    assert _row(key)["state"] == "completed"
    assert scalar("""SELECT o.window_end FROM research_proposal_outcomes r
                  JOIN research_portfolio_observations o ON o.id=r.observation_id""") == at(8)
    for table in ("research_proposal_outcomes", "research_grant_usage", "research_worker_assignments"):
        assert scalar(f"SELECT COUNT(*) FROM {table}") == 1
    assert pilot.status()["active_experiments"] == 0


def test_unavailable_week_cannot_retry_indefinitely(book: list[int], monkeypatch: pytest.MonkeyPatch) -> None:
    _change()
    key = _cycle()
    book[0] = 8
    with monkeypatch.context() as fault:
        _outage(fault, 8)
        for attempt in range(1, 4):
            assert _cycle() is None
            assert f"Retry {attempt} of 3" in _row(key)["reason"]
        assert _cycle() is None
        assert _row(key)["state"] == "held" and "unavailable" in _row(key)["reason"]
        assert pilot.status()["active_experiments"] == 0
    assert _cycle() is None
    assert scalar("SELECT COUNT(*) FROM research_proposal_outcomes") == 0
    assert scalar("SELECT COUNT(*) FROM research_grant_usage") == 1
    mission = queries.detail(_row(key)["mission_id"])
    assert mission["allowed_actions"] == ["cancel"]
    assert act(mission, "cancel", reason="Close the unavailable week.")["state"] == "cancelled"
    assert _row(key)["state"] == "stopped"


@pytest.mark.parametrize("stop", ["policy", "command"])
def test_stopping_a_retry_cannot_publish_later(
    book: list[int], monkeypatch: pytest.MonkeyPatch, stop: str,
) -> None:
    _change()
    key = _cycle()
    book[0] = 8
    with monkeypatch.context() as fault:
        _outage(fault, 8)
        assert _cycle() is None
    if stop == "command":
        mission = queries.detail(_row(key)["mission_id"])
        act(mission, "cancel", reason="End the frozen week.")
    else:
        _change("stopped", version=1)
    assert _row(key)["state"] == "stopped" and pilot.status()["active_experiments"] == 0
    assert _cycle(2 if stop == "policy" else 1) is None
    assert scalar("SELECT COUNT(*) FROM research_proposal_outcomes") == 0


def test_withdrawn_baseline_releases_the_slot_before_the_week_ends(book: list[int]) -> None:
    pilot.change(grants.Change(expected_version=0, mode="autonomous", grant={
        "scopes": ["paper_gap", "synthetic"], "expires_at": at(14), "concurrency": 1, "max_experiments": 2,
        "daily_tokens": 16, "weekly_tokens": 16,
    }))
    key = _cycle()
    assert _row(key)["scope"] == "paper_gap"
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE trades SET net_pnl_pct=NULL WHERE strategy_id=? AND opened_at<?", (A, at(0)))
    book[0] = 1
    next_key = _cycle()
    assert _row(key)["state"] == "held" and "revised" in _row(key)["reason"]
    assert pilot.detail(key)["assignment"]["ended_at"] == at(1)
    assert _row(next_key)["scope"] == "synthetic" and _row(next_key)["state"] == "dispatched"
    assert pilot.status()["active_experiments"] == 1 and pilot.status()["used_experiments"] == 2
    assert scalar("SELECT COUNT(*) FROM research_proposal_outcomes") == 0
    assert scalar("SELECT COUNT(*) FROM research_grant_usage WHERE released_at IS NOT NULL") == 1


def test_prepared_week_rejected_after_concurrent_correction(book: list[int]) -> None:
    _change()
    key = _cycle()
    book[0] = 8
    with db.get_db() as conn:
        conn.execute("BEGIN")
        prepared = mandates.prepare(conn)
        conn.commit()
        with db.get_db_immediate() as other:
            other.execute("UPDATE trades SET net_pnl_pct=NULL WHERE strategy_id=? AND opened_at<?", (A, at(0)))
        conn.execute("BEGIN IMMEDIATE")
        with pytest.raises(MissionError, match="profile changed"):
            mandates.settle(conn, finish_week=True, prepared=prepared)
    assert _row(key)["state"] == "dispatched"
    assert scalar("SELECT COUNT(*) FROM research_proposal_outcomes") == 0


def test_stop_can_commit_while_the_frozen_week_is_measured(
    book: list[int], monkeypatch: pytest.MonkeyPatch,
) -> None:
    _change()
    key = _cycle()
    book[0] = 8
    original = paper_observation.observe
    stopped = []

    def revoke_before_publication(conn: sqlite3.Connection, end: str) -> dict:
        if end == at(8) and not stopped:
            stopped.append(_change("stopped", version=1))
        return original(conn, end)

    monkeypatch.setattr(paper_observation, "observe", revoke_before_publication)
    with pytest.raises(MissionError):
        _cycle()
    assert stopped[0]["effective_mode"] == "stopped"
    assert _row(key)["state"] == "stopped"
    assert pilot.status()["active_experiments"] == 0
    assert scalar("SELECT COUNT(*) FROM research_proposal_outcomes") == 0


def test_failed_release_isolated_from_other_revocations(monkeypatch: pytest.MonkeyPatch) -> None:
    pilot.change(grants.Change(expected_version=0, mode="autonomous", grant={
        "scopes": ["paper_gap", "synthetic"], "expires_at": at(14), "concurrency": 2, "max_experiments": 2,
        "daily_tokens": 16, "weekly_tokens": 16,
    }))
    paper, other = _cycle(), _cycle()
    assert _row(paper)["scope"] == "paper_gap" and _row(other)["scope"] == "synthetic"
    original = grants.release

    def fault(conn: sqlite3.Connection, decision_id: str) -> bool:
        if decision_id == paper:
            raise MissionError("Test interruption after assignment release.")
        return original(conn, decision_id)

    with monkeypatch.context() as failure:
        failure.setattr(grants, "release", fault)
        stopped = _change("stopped", version=1)
        assert stopped["effective_mode"] == "stopped" and stopped["active_experiments"] == 1
        assert _row(other)["state"] == "stopped" and pilot.detail(other)["assignment"]["ended_at"]
        assert _row(paper)["state"] == "dispatched" and "incomplete" in _row(paper)["reason"]
        assert pilot.detail(paper)["assignment"]["ended_at"] is None
        assert scalar("SELECT status FROM research_attempts") == "cancelled"
    assert _cycle(version=2) is None
    assert _row(paper)["state"] == "stopped" and pilot.status()["active_experiments"] == 0
    assert scalar("SELECT COUNT(*) FROM research_proposal_outcomes") == 0
