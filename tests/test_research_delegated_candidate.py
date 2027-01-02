"""B2 rehearsal. A paper finding cannot commission work. An operator separately
requests an idea and a directed test. The developer and operator are scripted.
The two missions have no automatic link or shared commissioning permission.
"""

import json
from typing import Any

import pytest

from forven import db, strategy_creation
from forven.agents.context import reset_tool_context, set_tool_context
from forven.backtesting import register_backtesting_strategy
from forven.gauntlet import settings
from forven.hypotheses import create_hypothesis
from forven.research_missions import candidate, commands, experiments, policy, portfolio, queries
from forven.research_missions.models import MissionError
from tests.mission_helpers import act, decision, scalar, start
from tests.mission_paper_helpers import A, B
from tests.test_research_delegated_paper import (
    _change, _cycle, _row, at, book as book, enabled as enabled, isolated as isolated, profile as profile,
)
from tests.test_research_mission_handoff import (
    _await, consumer_index as consumer_index, favorable_lake as favorable_lake, lake_root as lake_root,
)

DEVELOPER = strategy_creation.CREATION_AGENT_ID


@pytest.fixture
def gap(book: list[int], favorable_lake: None, monkeypatch: pytest.MonkeyPatch) -> dict:
    with monkeypatch.context() as clock:
        clock.setattr(policy, "now", lambda: at(book[0]))
        _change()
        key = _cycle()
        assert key
        book[0] = 8
        assert _cycle() is None
        finding, = portfolio.list_proposals()["items"]
        assert finding["issue"]["key"] == f"overlap:{A}:{B}"
        assert finding["follow_up"] == "persisted"
        assert finding["evidence_digest"] == _row(key)["evidence_digest"]
        return finding


def test_paper_grant_stops_before_developer_work(gap: dict) -> None:
    mission = queries.detail(gap["mission_id"])
    assert mission["state"] == "completed" and "handoff" not in mission["allowed_actions"]
    with pytest.raises(MissionError):
        act(mission, "handoff", reason="No commissioning authority.")
    for table in ("agent_tasks", "idea_submissions", "research_handoffs", "gauntlet_workflows"):
        assert scalar(f"SELECT COUNT(*) FROM {table}") == 0


@pytest.fixture
def registration(gap: dict, auto_screen: bool, monkeypatch: pytest.MonkeyPatch) -> tuple[str, str | None]:
    if not auto_screen:
        # Simulate an installation without automatic quick screening. No settings writes.
        snapshot = settings.build_settings_snapshot()
        snapshot["workflow"]["auto_quick_screen_enabled"] = False
        monkeypatch.setattr(settings, "build_settings_snapshot", lambda: snapshot)
    with db.get_db_immediate() as conn:
        conn.execute("INSERT OR IGNORE INTO agents(id,name,role,enabled) VALUES(?,?,?,1)",
                     (DEVELOPER, "Developer", "strategy-developer"))
    # Deliberate operator action. Evidence references in notes grant no capabilities.
    concept = dict(
        title="Volume filter for overlapping BTC entries",
        market_thesis="The two BTC paper strategies often trade together.",
        mechanism="Test a volume condition against the unfiltered pullback rule.",
        target_assets=["BTC/USDT"], target_timeframes=["4h"],
    )
    request = dict(**concept, submission_id=f"gap:{gap['evidence_digest']}",
                   notes=f"Paper proposal {gap['id']} follow-up {gap['follow_up_id']}")
    receipt = strategy_creation.submit_idea(**request)
    assert receipt["ok"] and receipt["disposition"] == "created", receipt
    assert strategy_creation.submit_idea(**request) == {**receipt, "disposition": "reused"}
    conflict = strategy_creation.submit_idea(**{**request, "title": "Different request"})
    assert conflict["error_code"] == "submission_conflict"
    task, = db.claim_pending_agent_tasks(DEVELOPER, limit=1)
    assert scalar("SELECT COUNT(*) FROM idea_submissions") == 1
    assert scalar("SELECT COUNT(*) FROM agent_tasks WHERE agent_id=?", DEVELOPER) == 1
    assert task["id"] == receipt["task_id"] and task["source"] == "user"
    assert json.loads(task["input_data"])["operator_idea"]["notes"] == request["notes"]
    assert not db.claim_pending_agent_tasks(DEVELOPER, limit=1)
    tokens = set_tool_context(DEVELOPER, task["display_id"], tools_context="develop")
    try:
        idea = create_hypothesis(**concept, lane="research", source_type="test")
        strategy_creation.record_selection_end("4h", "2025-12-31T20:00:00+00:00")
        result = register_backtesting_strategy({
            "name": concept["title"], "type": "rule_engine", "params": experiments._rules()[0],
            "symbol": "BTC/USDT", "timeframe": "4h", "hypothesis_id": idea["id"],
        }, worker_task=(DEVELOPER, task["display_id"]))
    finally:
        reset_tool_context(tokens)
    sid = result["strategy_id"]
    assert result["stage"] == "quick_screen", result
    with db.get_db_immediate() as conn:
        assert conn.execute("""
            UPDATE agent_tasks SET status='done' WHERE id=? AND strategy_id=? AND status='running'
        """, (task["id"], sid)).rowcount == 1
    assert strategy_creation.submit_idea(**request)["task_id"] == task["id"]
    assert scalar("SELECT COUNT(*) FROM strategies WHERE origin_task_id=?", task["display_id"]) == 1
    assert bool(result["gauntlet_workflow_id"]) is auto_screen
    assert scalar("SELECT COUNT(*) FROM gauntlet_workflows") == int(auto_screen)
    return sid, result["gauntlet_workflow_id"]


@pytest.mark.parametrize("auto_screen,held", [(True, False), (False, False), (False, True)])
def test_directed_handoff_keeps_one_pristine_workflow(
    registration: tuple[str, str | None], monkeypatch: pytest.MonkeyPatch, held: bool, auto_screen: bool,
) -> None:
    sid, workflow = registration
    ready = _await(start(source="local", strategy_id=sid))
    if held:
        db.insert_approval("task_approval", payload={"task_id": ready["attempts"][0]["task_id"]})
        with pytest.raises(MissionError):
            act(ready, "handoff", reason="A new approval is pending.")
        assert scalar("SELECT COUNT(*) FROM research_handoffs") == 0
    else:
        original = candidate.submit
        calls = []

        def lose_response(*args: Any, **kwargs: Any) -> None:
            calls.append(original(*args, **kwargs)["workflow_id"])
            raise TimeoutError("after commit")

        monkeypatch.setattr(candidate, "submit", lose_response)
        cmd = decision(ready, "handoff", reason="Request canonical validation.")
        accepted = commands.execute(ready["id"], cmd)
        assert commands.execute(ready["id"], cmd) == accepted
        assert accepted["handoff"]["strategy_id"] == sid and accepted["handoff"]["status"] == "accepted"
        assert calls == [accepted["handoff"]["workflow_id"]]
        if workflow:
            assert calls == [workflow]
        workflow, = calls
        assert scalar("SELECT COUNT(*) FROM research_handoffs") == 1
    assert scalar("SELECT COUNT(*) FROM gauntlet_workflows") == int(not held)
    if not held:
        assert scalar("SELECT status FROM gauntlet_workflows WHERE id=?", workflow) == "pending"
    assert scalar("SELECT COUNT(*) FROM gauntlet_steps WHERE attempt_count>0") == 0
    assert scalar("SELECT stage FROM strategies WHERE id=?", sid) == "quick_screen"
