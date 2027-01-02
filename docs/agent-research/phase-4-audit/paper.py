"""Isolated replays of original symptoms. These assertions describe defects."""

from __future__ import annotations

import sqlite3

import pytest

from forven import db
from forven.research_missions import (
    paper_observation,
    portfolio,
    queries,
    research_pilot as pilot,
    research_policy as grants,
)
from tests.mission_helpers import scalar
from tests.mission_paper_helpers import A, C, change_fills
from tests.test_research_delegated_paper import (
    at,
    book as book,
    profile as profile,
    isolated as isolated,
    enabled as enabled,
    _change,
    _cycle,
    _request,
    _row,
)


def test_observation_service_failure_is_terminal(
    book: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    _change()
    key = _cycle()
    assert _row(key)["state"] == "dispatched"
    book[0] = 8
    original = paper_observation.observe
    with monkeypatch.context() as fault:

        def outage(connection: sqlite3.Connection, end: str) -> dict:
            if end == at(8):
                raise sqlite3.OperationalError("temporary observation read failure")
            return original(connection, end)

        fault.setattr(paper_observation, "observe", outage)
        assert _cycle() is None
    assert _cycle() is None
    row = _row(key)
    mission = queries.detail(row["mission_id"])
    print(
        "transient outage",
        row["state"],
        mission["state"],
        mission["allowed_actions"],
        mission["next_action"],
    )
    assert row["state"] == "held" and mission["state"] == "blocked"
    assert scalar("SELECT COUNT(*) FROM research_proposal_outcomes") == 0
    assert not mission["allowed_actions"]


def test_withdrawn_baseline_holds_only_slot(book: list[int]) -> None:
    pilot.change(
        grants.Change(
            expected_version=0,
            mode="autonomous",
            grant={
                "scopes": ["paper_gap", "synthetic"],
                "expires_at": at(14),
                "concurrency": 1,
                "max_experiments": 2,
                "daily_tokens": 16,
                "weekly_tokens": 16,
            },
        )
    )
    key = _cycle()
    assert _row(key)["scope"] == "paper_gap"
    with db.get_db_immediate() as conn:
        conn.execute(
            "UPDATE trades SET net_pnl_pct=NULL WHERE strategy_id=? AND opened_at<?",
            (A, at(0)),
        )
    for d in (1, 3, 7):
        book[0] = d
        issue = portfolio.list_proposals(_row(key)["source_id"])["items"][0]
        assert issue["stale"]
        result = pilot.cycle(pilot.Cycle(expected_version=1))
        print(
            "day",
            d,
            "proposal stale",
            issue["stale"],
            "decision",
            pilot.detail(key)["state"],
            result,
        )
        assert (
            _row(key)["state"] == "dispatched"
            and pilot.status()["active_experiments"] == 1
        )
        assert not result["id"]
    book[0] = 8
    subsequent = _cycle()
    assert _row(subsequent)["scope"] == "synthetic" and _row(key)["state"] == "held"


def test_four_stale_candidates_hide_a_verified_revision() -> None:
    _change()
    with db.get_db_immediate() as conn:
        old = [
            r[0]
            for r in conn.execute(
                "SELECT net_pnl_pct FROM trades WHERE strategy_id=? ORDER BY opened_at",
                (C,),
            )
        ]
        same = [
            r[0]
            for r in conn.execute(
                "SELECT net_pnl_pct FROM trades WHERE strategy_id=? ORDER BY opened_at",
                (A,),
            )
        ]
        change_fills(conn, C, direction="long", size=0.05, returns=same)
    portfolio.scan(portfolio.Scan(include_previous=True))
    before = portfolio.list_proposals()["items"]
    print("before", [r["issue"]["key"] for r in before])
    assert len(before) == 5
    with db.get_db_immediate() as conn:
        change_fills(conn, C, direction="short", size=0.25, returns=old)
    for _ in range(2):
        result = pilot.cycle(pilot.Cycle(expected_version=1))
        after = portfolio.list_proposals()["items"]
        print(
            "after",
            result,
            [(r["version"], r["stale"], (r["issue"] or {}).get("key")) for r in after],
        )
        assert sum(1 for r in after if r["stale"]) == 4
        assert len(after) == 5 and result["id"] is None
    assert scalar("SELECT COUNT(*) FROM research_decisions") == 0
    assert pilot.status()["active_experiments"] == 0


def test_assisted_reconfirms_an_impossible_week_daily(book: list[int]) -> None:
    _change("assisted", expires=7)
    for day in (0, 1, 2):
        book[0] = day
        key = _cycle()
        assert pilot.detail(key)["actionable"]
        final = pilot.decide(key, _request(key))
        print("day", day, final["state"], final["reason"])
        assert final["state"] == "held"
    assert scalar("SELECT COUNT(*) FROM research_decisions") == 3
    assert scalar("SELECT COUNT(*) FROM research_grant_usage") == 0
