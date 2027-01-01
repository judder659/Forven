"""A grant replacement cannot conceal missing delegated comparison receipts."""

from datetime import datetime, timedelta

import pytest

from forven import db
from forven.research_missions import policy, research_policy as grants, research_routes as routes
from forven.research_missions.models import MissionError
from tests.test_research_cohort_report import active as active, client as client, finished as finished, paper as paper
from tests.test_research_routes import _ROUTING, _SETTINGS, grant, plan, proof


def test_prior_receipt_loss_stops_missions_planning_and_reserved_send(
    finished: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Cross a Monday boundary. A seven-day reporting window cannot fence spending.
    later = (datetime.fromisoformat(policy.now()) + timedelta(days=9)).isoformat(timespec="microseconds")
    monkeypatch.setattr(policy, "now", lambda: later)
    monkeypatch.setattr("forven.model_selection._provider_has_token",
                        lambda *a, **kw: pytest.fail("No credential access"))
    db.kv_set("forven:connected-providers", ["lmstudio", "openai"])
    db.kv_set("forven:settings", _SETTINGS)
    db.kv_set("forven:model-routing", _ROUTING)
    with db.get_db_immediate() as conn:
        conn.execute("INSERT OR REPLACE INTO agents(id,name,role,enabled,model) VALUES('brain','Planner','brain',1,NULL)")
        grant(conn, scopes=["research", "queue_replay"])
        task = plan(version=2, source_at=later)
        evidence = (proof(verified_at=later),)
        assert routes.explain_recording(conn, task, evidence)["status"] == "eligible"
        key = routes.reserve(conn, task, evidence)
        for damage in (
            "DELETE FROM agent_model_calls",
            "DELETE FROM research_reservations",
            "UPDATE agent_model_calls SET input_tokens=input_tokens+1",
            "UPDATE agent_call_reservations SET state='released' WHERE task_id<>0",
            "INSERT INTO agent_model_calls SELECT 'extra',task_id,agent_id,provider,model_id,"
            "input_tokens,output_tokens,cost_usd,estimated_cost_usd,created_at FROM agent_model_calls",
        ):
            conn.execute("SAVEPOINT damage")
            conn.execute(damage)
            with pytest.raises(MissionError, match="Reconcile the delegated"):
                grants.reserve(conn, 2, mode="autonomous", scope="queue_replay", decision_id="new", source_at=later)
            with pytest.raises(MissionError, match="Reconcile the delegated"):
                routes.dispatch(conn, key, task, evidence)
            routes.release(conn, key)
            with pytest.raises(MissionError, match="Reconcile the delegated"):
                routes.reserve(conn, plan(version=2, source_at=later), evidence)
            assert grants.status(conn)["used_experiments"] == 0
            conn.execute("ROLLBACK TO damage")
            conn.execute("RELEASE damage")
        # The original reservation can still dispatch once after the evidence is restored.
        routes.dispatch(conn, key, task, evidence)
        assert routes.usage(conn)["attempts"] == 1
