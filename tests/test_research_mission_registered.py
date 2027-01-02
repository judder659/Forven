"""Exercise normal developer registration before a directed local comparison."""

from __future__ import annotations

from datetime import datetime

import pytest

from forven import backtesting, db, hypotheses, strategy_creation
from forven.agents.context import reset_tool_context, set_tool_context
from forven.gauntlet import store
from forven.gauntlet.tasks import _prior_research_end
from forven.market_data import local_market_replay
from forven.research_missions import commands, experiments, policy, queries, review_state, worker
from forven.strategies.candidate_checks import check_candidate_trades
from tests.mission_helpers import decision, scalar, start
from tests.test_data_next_readiness import consumer_index as consumer_index
from tests.test_data_next_readiness import lake_root as lake_root
from tests.test_research_mission_handoff import favorable_lake as favorable_lake


def _no_transport(*args: object, **kwargs: object) -> None:
    pytest.fail("The registration preview and comparison must use local data.")


def _register() -> tuple[str, str, str]:
    """Let the normal registration and preview code write both links and the actual observed cutoff."""
    developer = strategy_creation.CREATION_AGENT_ID
    idea = hypotheses.create_hypothesis(
        title="Volume on sideways pullbacks", market_thesis=experiments.CLAIM,
        mechanism=experiments.RULE_DESCRIPTION, target_assets=["BTC/USDT"], target_timeframes=["4h"],
        source_type="operator",
    )
    with db.get_db_immediate() as conn:
        conn.execute("INSERT OR IGNORE INTO agents(id,name,role) VALUES(?,?,?)", (developer, "Developer", developer))
        key, ref = db.create_task_container(
            conn, developer, strategy_creation.CREATION_TASK_TYPE, "Develop the filtered rule", "",
            {"hypothesis_id": idea["id"]}, source="user",
        )
        conn.execute("UPDATE agent_tasks SET created_at=? WHERE id=?", (policy.now(), key))
    task, = db.claim_pending_agent_tasks(developer)
    assert task["id"] == key
    tokens = set_tool_context(developer, ref, tools_context="develop")
    try:
        with local_market_replay():
            proposal, _ = experiments._rules()
            registered = backtesting.register_backtesting_strategy(
                {"name": "Sideways pullback", "type": "rule_engine", "params": proposal,
                 "symbol": "BTC/USDT", "timeframe": "4h", "hypothesis_id": idea["id"]},
                worker_task=(developer, ref),
            )
            sid = registered["strategy_id"]
            assert registered["certified"] and registered["stage"] == "quick_screen"
            assert registered["params"] == proposal and registered["gauntlet_workflow_id"]
            preview = check_candidate_trades(sid)
            assert preview.status == "ok" and preview.trades >= preview.min_trades
    finally:
        reset_tool_context(tokens)
    with db.get_db_immediate() as conn:
        assert conn.execute(
            "UPDATE agent_tasks SET status='done',completed_at=? WHERE id=? AND strategy_id=? AND status='running'",
            (policy.now(), key, sid),
        ).rowcount == 1
    return sid, ref, registered["gauntlet_workflow_id"]


@pytest.mark.parametrize("phase2", [False, True])
def test_registered_rule_reuses_original_unclaimed_workflow_across_restart(
    favorable_lake: None, monkeypatch: pytest.MonkeyPatch, phase2: bool,
) -> None:
    monkeypatch.setenv("FORVEN_RESEARCH_PHASE2", "1" if phase2 else "0")
    monkeypatch.setattr("socket.socket.connect", _no_transport)
    monkeypatch.setattr("forven.market_data.fetch_market_candles", _no_transport)
    monkeypatch.setattr("forven.market_data._binance_futures_exchange", _no_transport)
    monkeypatch.setattr("forven.market_data._fetch_binance_funding_series_raw", _no_transport)
    with monkeypatch.context() as registration:
        # The developer preview reads local parquet through the calling thread's replay context.
        registration.setenv("FORVEN_BACKTEST_PROCESS_ISOLATION", "0")
        sid, ref, workflow_id = _register()
    mission = start(source="local", strategy_id=sid)
    assert worker.process_one()
    pending = queries.detail(mission["id"])
    assert pending["state"] == "awaiting_decision" and pending["handoff"] is None
    experiment, = pending["experiments"]
    assert experiment["conclusion"] == "supported_in_scope"
    if phase2:
        current = review_state.detail(experiment["id"])
        assert current["state"] == "unreviewed" and not current["eligible"]
        assert all(run["status"] == "measured" for run in experiment["runs"])
        assert "handoff" in pending["allowed_actions"]
    else:
        assert "declaration" not in experiment and "runs" not in experiment
    cutoff = datetime.fromisoformat(experiment["cutoff"])
    assert strategy_creation.observed_selection_end(ref) == cutoff

    lookup = "SELECT display_id FROM hypotheses WHERE id=(SELECT hypothesis_id FROM strategies WHERE id=?)"
    display = scalar(lookup, sid)
    db.init_db()
    assert scalar("SELECT display_id FROM hypotheses WHERE id='HYP-LEGACY'") == "H000"
    assert scalar(lookup, sid) == display
    command = decision(pending, "handoff", reason="Queue independent validation of this registered candidate.")
    accepted = commands.execute(mission["id"], command)
    assert commands.execute(mission["id"], command) == accepted
    assert accepted["handoff"]["workflow_id"] == workflow_id
    if phase2:
        current = review_state.detail(experiment["id"])
        assert current["state"] == "unreviewed" and not current["eligible"]
    assert strategy_creation.discovery_provenance(ref, strategy_id=sid)["preview_trials"] == 2
    workflow = store.get_latest_workflow_for_strategy(sid)
    assert workflow["status"] == "pending" and _prior_research_end(workflow) == (cutoff, False)
    assert scalar("SELECT COUNT(*) FROM gauntlet_workflows") == 1
    assert scalar("SELECT COUNT(*) FROM gauntlet_steps WHERE attempt_count>0") == 0
    assert scalar("SELECT COUNT(*) FROM strategies") == 1
    assert scalar("SELECT COUNT(*) FROM agent_model_calls") == 1
