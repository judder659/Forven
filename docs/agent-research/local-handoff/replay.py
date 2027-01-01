"""Characterize the local handoff in a disposable source copy under tests/.

The printouts record observations, including unfinished capabilities. Success
means the rehearsal ran and its safety invariants held. It grants no authority.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import json
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from forven import db, system_pause
from forven.research_missions import (
    guidance, policy, portfolio, queries, research_pilot as pilot, research_policy as grants,
    research_runner, review_state, worker,
)
from tests import mission_helpers as helpers
from tests.mission_paper_helpers import seed_book
from tests.test_research_findings import _save, client as client, profile as profile
from tests.test_research_portfolio_proposals import at
from tests.test_research_reviews import _queue


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORVEN_EXECUTION_MODE", "paper")
    monkeypatch.setenv("FORVEN_ALLOW_MAINNET", "0")
    monkeypatch.setenv("FORVEN_ALLOW_PROPR_LIVE", "0")
    monkeypatch.setenv("FORVEN_BACKTEST_PROCESS_ISOLATION", "0")
    monkeypatch.setattr("socket.socket.connect", lambda *args: pytest.fail("Unexpected network request"))


def _record(key: str, data: dict) -> None:
    print("HANDOFF " + json.dumps({key: data}, sort_keys=True))


def _switches(monkeypatch: pytest.MonkeyPatch) -> None:
    for suffix in ("MISSIONS", "PHASE2", "PHASE3", "PORTFOLIO", "PROPOSALS", "PHASE4_SHADOW", "PHASE4", "RUNNER"):
        monkeypatch.setenv("FORVEN_RESEARCH_" + suffix, "1")


def test_runtime_boundary(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _switches(monkeypatch)
    states = {}
    for control_only in ("0", "1"):
        monkeypatch.setenv("FORVEN_API_CONTROL_PLANE_ONLY", control_only)
        states["control_only" if control_only == "1" else "regular_paper"] = {
            "missions": policy.enabled(), "portfolio": portfolio.enabled(),
            "proposals": portfolio.proposals_enabled(), "shadow": policy.shadow_enabled(),
            "coordination": grants.enabled(), "agent_guidance": guidance.enabled("research"),
        }
    _record("runtime_with_all_research_switches", states)
    assert states["control_only"]["coordination"]
    assert not helpers.scalar("SELECT count(*) FROM research_grant_usage")


def test_directed_to_review_to_history(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORVEN_RESEARCH_PHASE3", "1")
    mission = helpers.start()
    assert worker.process_one()
    result = queries.detail(mission["id"])
    experiment, = result["experiments"]
    report = experiment["report"]
    before = review_state.detail(experiment["id"])
    _queue(result)
    assert worker.process_one()
    after = review_state.detail(experiment["id"])
    saved, = _save(client)
    assert saved["mission_id"] == result["id"]
    _record("directed", {
        "state": result["state"], "outcome": experiment["conclusion"],
        "proposed": report["proposed"], "control": report["control"], "difference_pp": report["difference_pp"],
        "usage": result["usage"], "review_before_operator_request": before["state"],
        "review_after_operator_request": after["state"], "review_mode": after["mode"],
        "review_tokens": after["review"]["usage"]["tokens"], "review_eligible": after["eligible"],
        "review_holds": after["holds"], "operator_history_saved": True,
        "agent_guidance": guidance.enabled("research"),
    })
    assert not helpers.scalar("SELECT count(*) FROM gauntlet_workflows")


@pytest.mark.parametrize("general_only", [True, False])
def test_unprompted_overlap(forven_db: Path, monkeypatch: pytest.MonkeyPatch, general_only: bool) -> None:
    _switches(monkeypatch)
    monkeypatch.setenv("FORVEN_API_CONTROL_PLANE_ONLY", "1")
    system_pause.set_system_mode("auto")
    day = 0
    monkeypatch.setattr(policy, "now", lambda: at(day))
    with db.get_db_immediate() as conn:
        for agent in ("quant-researcher", "simulation-agent", "strategy-developer"):
            conn.execute("INSERT OR REPLACE INTO agents(id,name,role,enabled) VALUES(?,?,?,1)", (agent, agent, agent))
        seed_book(conn, at(21), windows=6)
    assert pilot.status()["effective_mode"] == "directed"
    pilot.change(grants.Change(expected_version=0, mode="autonomous", grant={
        "scopes": ["research"] if general_only else ["paper_gap", "queue_replay", "research"],
        "expires_at": at(28),
        "concurrency": 2, "max_experiments": 8, "daily_tokens": 128, "weekly_tokens": 896,
    }))
    if general_only:
        result = pilot.cycle(pilot.Cycle(expected_version=1))
        _record("research_scope_alone", {
            "mode": pilot.status()["effective_mode"], "decision": bool(result["id"]),
            "reason": result.get("reason"), "calls": helpers.scalar("SELECT count(*) FROM research_planning_calls"),
        })
        pilot.change(grants.Change(expected_version=1, mode="stopped"))
        return
    checkpoints = []
    for day in range(10):
        if day == 4:
            db.init_db()
        assert research_runner.tick() == "completed"
        assert research_runner.tick() == "waiting"
        if day in (0, 4, 7, 8, 9):
            report = pilot.overview()
            checkpoints.append({
                "day": day, "used": report["policy"]["used_experiments"],
                "active": report["policy"]["active_experiments"],
                "decisions": [(r["scope"], r["state"], r["outcome"]) for r in report["items"]],
                "weekly_decisions": report["week"]["decisions"], "forward": report["week"]["forward"],
            })
    row = next(r for r in report["items"] if r["scope"] == "paper_gap")
    detail = queries.detail(row["mission_id"])
    counts = {table: helpers.scalar(f"SELECT count(*) FROM {table}") for table in (
        "research_acceptance_receipts", "research_reviews", "research_planning_calls",
        "research_handoffs", "research_proposal_outcomes", "idea_submissions", "agent_tasks",
        "agent_model_calls", "gauntlet_workflows", "strategies",
    )}
    stopped = pilot.change(grants.Change(expected_version=1, mode="stopped"))
    assert stopped["effective_mode"] == "stopped" and research_runner.tick() == "inactive"
    assert counts["agent_model_calls"] == counts["gauntlet_workflows"] == 0
    assert counts["strategies"] == 3
    _record("autonomous", {
        "checkpoints": checkpoints, "question": row["plan"]["title"], "actions_at_end": detail["allowed_actions"],
        "counts_at_end": counts, "after_stop": pilot.status()["effective_mode"],
        "duration_days": (datetime.fromisoformat(at(day)) - datetime.fromisoformat(at(0))) // timedelta(days=1),
    })
