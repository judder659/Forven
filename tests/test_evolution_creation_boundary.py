"""Automatic strategy creation must wait for the dated Gauntlet workflow."""

from __future__ import annotations

import json

import pytest

from forven import db, evolution
from forven.gauntlet import engine
from forven.gauntlet.store import get_latest_workflow_for_strategy
from tests.test_gauntlet_queue_integrity import _strategy


def _registered(stage: str, payload: str) -> str:
    sid = _strategy()
    with db.get_db() as conn:
        # A second registration from one task has only origin_task_id as its link.
        conn.execute(
            "INSERT INTO agent_tasks(type,agent_id,display_id,status,input_data) "
            "VALUES ('generate_strategies','strategy-developer','T750','done',?)", (payload,),
        )
        conn.execute(
            "UPDATE strategies SET origin_task_id='T750',owner='simulation-agent',stage=?,status=? WHERE id=?",
            (stage, stage, sid),
        )
    return sid


@pytest.mark.parametrize("stage", ["quick_screen", "gauntlet"])
@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("outside_idea", [True, False])
def test_automatic_registration_waits_for_backfill_and_respects_holds(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, stage: str, enabled: bool, outside_idea: bool,
) -> None:
    sid = _registered(stage, json.dumps({"origin_mode": "autonomous_creation", "outside_idea": outside_idea}))
    db.kv_set("forven:pipeline:settings", {"gauntlet_auto_quick_screen_enabled": enabled})

    def unexpected(*args: object, **kwargs: object) -> None:
        pytest.fail("Automatic registration reached undated validation or promotion")

    for name in (
        "_attempt_stage_promotion", "_run_backtest_validation_matrix_sync",
        "_advance_gauntlet_readiness", "assign_task",
    ):
        monkeypatch.setattr(evolution, name, unexpected)

    assert evolution.run_testing_step()["workflow_deferred_ids"] == [sid]
    assert get_latest_workflow_for_strategy(sid) is None
    assert engine.backfill_missing_quick_screen_workflows(limit=1) == int(enabled)
    if enabled:
        workflow = get_latest_workflow_for_strategy(sid)
        assert workflow["status"] == "pending"
        step = engine.claim_next_step(workflow["id"])
        engine.block_step(step["id"], "blocked_runtime", message="offline")
        assert evolution.run_testing_step()["workflow_deferred_ids"] == [sid]
        assert get_latest_workflow_for_strategy(sid)["status"] == "blocked_runtime"
        engine.cancel_workflow(workflow["id"], actor="operator")
        evolution.run_testing_step(code_first=False)
        assert get_latest_workflow_for_strategy(sid)["status"] == "cancelled"
    else:
        assert get_latest_workflow_for_strategy(sid) is None


@pytest.mark.parametrize("payload", ['{"origin_mode":"operator_idea"}', "{}", "legacy"])
def test_manual_and_legacy_registrations_keep_the_existing_path(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, payload: str,
) -> None:
    sid = _registered("gauntlet", payload)
    monkeypatch.setattr(evolution, "_advance_gauntlet_readiness", lambda **kw: {"action": "none"})
    outcome = evolution.run_testing_step()
    assert [row["strategy_id"] for row in outcome["gate_results"]] == [sid]
    assert not outcome.get("workflow_deferred_ids")
