"""Isolated audit snapshot. These tests check observations before remediation."""

from datetime import datetime, timedelta

import pytest

from forven.research_missions import (
    policy,
    research_pilot as pilot,
    research_policy as grants,
    research_runner,
)
from tests.mission_helpers import scalar
from tests.test_research_delegated_paper import (
    at,
    book as book,
    enabled as enabled,
    isolated as isolated,
    profile as profile,
)


def test_obsolete_runner_still_admits_a_mission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pause A between its committed runner slot and cycle. Let B take next slot and finish. Resume A."""
    monkeypatch.setenv("FORVEN_RESEARCH_RUNNER", "1")
    monkeypatch.setattr(
        "socket.socket.connect", lambda *args: pytest.fail("Unexpected network access")
    )
    pilot.change(
        grants.Change(
            expected_version=0,
            mode="autonomous",
            grant={
                "scopes": ["synthetic", "paper_gap"],
                "expires_at": at(14),
                "concurrency": 2,
                "max_experiments": 2,
                "daily_tokens": 16,
                "weekly_tokens": 16,
            },
        )
    )
    original = pilot.cycle
    observed = []

    def replaced(request: pilot.Cycle) -> dict:
        newer_stamp = (datetime.fromisoformat(at(0)) + timedelta(minutes=6)).isoformat(
            timespec="microseconds"
        )
        monkeypatch.setattr(policy, "now", lambda: newer_stamp)
        monkeypatch.setattr(pilot, "cycle", original)
        assert research_runner.tick() == "completed"
        report = pilot.overview()
        assert report["policy"]["active_experiments"] == 1
        assert report["items"][0]["scope"] == "paper_gap"
        observed.append(report["last_check"])
        return original(request)

    monkeypatch.setattr(pilot, "cycle", replaced)
    assert research_runner.tick() == "failed"
    report = pilot.overview()
    assert report["last_check"] == observed[0]
    assert report["last_check"]["result"] == "completed"
    assert report["policy"]["active_experiments"] == 2
    assert report["items"][0]["scope"] == "synthetic"
    assert (
        scalar("SELECT COUNT(*) FROM agent_tasks WHERE status='mission_pending'") == 1
    )
    assert scalar("SELECT COUNT(*) FROM research_grant_usage") == 2
    assert research_runner.tick() == "waiting"


@pytest.mark.parametrize("damage", [False, True])
def test_expired_lease_unsent_disagreement_rolls_back_stop(
    monkeypatch: pytest.MonkeyPatch, damage: bool
) -> None:
    from forven import db
    from forven.research_missions import budgets, worker
    from forven.research_missions.models import Blocked

    monkeypatch.setattr(
        "socket.socket.connect", lambda *args: pytest.fail("Unexpected network access")
    )
    monkeypatch.setenv("FORVEN_BACKTEST_PROCESS_ISOLATION", "0")
    pilot.change(
        grants.Change(
            expected_version=0,
            mode="autonomous",
            grant={
                "scopes": ["synthetic"],
                "expires_at": at(14),
                "concurrency": 1,
                "max_experiments": 2,
                "daily_tokens": 16,
                "weekly_tokens": 16,
            },
        )
    )
    assert pilot.cycle(pilot.Cycle(expected_version=1))["id"]

    def interrupted(*args: object) -> None:
        raise SystemExit

    monkeypatch.setattr(budgets, "_authorize_send", interrupted)
    with pytest.raises(SystemExit):
        worker.process_one(delegated_only=True)
    assert scalar("SELECT state FROM research_reservations") == "reserved"
    assert scalar("SELECT state FROM agent_call_reservations") == "pending"
    later = (datetime.fromisoformat(at(0)) + timedelta(minutes=6)).isoformat(
        timespec="microseconds"
    )
    monkeypatch.setattr(policy, "now", lambda: later)
    stop = grants.Change(expected_version=1, mode="stopped")
    if damage:
        with db.get_db_immediate() as conn:
            conn.execute(
                "UPDATE agent_call_reservations SET state='held' WHERE state='pending'"
            )
        with pytest.raises(Blocked, match="disagree"):
            pilot.change(stop)
        assert pilot.status()["effective_mode"] == "autonomous"
        assert scalar("SELECT COUNT(*) FROM research_policy_versions") == 1
        assert scalar("SELECT status FROM research_attempts") == "running"
    else:
        assert pilot.change(stop)["effective_mode"] == "stopped"
        assert scalar("SELECT state FROM research_reservations") == "released"
        assert scalar("SELECT status FROM research_attempts") == "cancelled"
