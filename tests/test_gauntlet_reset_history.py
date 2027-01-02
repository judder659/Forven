"""Resets may clear steps but never erase bars already used to select a strategy."""
from __future__ import annotations

import json
import sqlite3
from datetime import timedelta

import pytest

from forven.db import get_db
from forven.gauntlet import engine, store, tasks
from tests.test_gauntlet_queue_integrity import _workflow
from tests.test_gauntlet_research_calendar import _optimizer_config, _plan


def _dated_screen() -> dict:
    workflow = _workflow()
    with get_db() as conn:
        conn.execute(
            """UPDATE gauntlet_steps SET status='passed', output_json=?
               WHERE workflow_id=? AND step_key='quick_screen'""",
            (json.dumps({"research_calendar": _plan().as_dict()}), workflow["id"]),
        )
    return workflow


def _reset(workflow: dict) -> dict:
    engine.restart_workflow_with_current_settings(workflow["strategy_id"], created_by="operator", reason="review")
    with get_db() as conn:
        return json.loads(conn.execute(
            """SELECT payload_json FROM gauntlet_events WHERE workflow_id=? AND event_type='workflow_reset'
               ORDER BY id DESC LIMIT 1""", (workflow["id"],),
        ).fetchone()[0])


@pytest.mark.parametrize("legacy", [False, True])
def test_reviewed_restart_preserves_unacknowledged_confirmation_close(forven_db: object, legacy: bool) -> None:
    workflow = _dated_screen()
    detail = store.get_workflow_detail(workflow["id"])
    step = next(row for row in detail["steps"] if row["step_key"] == "confirmation_backtest")
    config = {"as_of": workflow["created_at"], "coverage_snapshot": "candidate", "engine_version": 14}
    if not legacy:
        config["pinned_request"] = {"step_id": step["id"]}
    last = _plan().validation_not_before + timedelta(days=1)
    with get_db() as conn:
        conn.execute(
            """INSERT INTO backtest_results(result_id,strategy_id,result_type,timeframe,end_date,config_json,metrics_json)
               VALUES ('orphan',?,'backtest','1h',?,?, '{"status":"succeeded"}')""",
            (workflow["strategy_id"], last.isoformat(), json.dumps(config)),
        )
    engine.block_step(step["id"], "blocked_operator", message="Inputs changed",
                      retryable=False, payload={"reason_code": "pinned_inputs_changed"})
    engine.retry_step(step["id"], actor="operator")
    restarted = store.get_workflow_detail(workflow["id"])
    reset = next(row for row in restarted["events"] if row["event_type"] == "workflow_reset")
    assert json.loads(reset["payload_json"])["prior_observed_close"] == (last + timedelta(hours=1)).isoformat()
    assert tasks._prior_window_issue(restarted["workflow"], _plan())["reason_code"] == "prior_research_overlap"


@pytest.mark.parametrize("snapshot", [{}, {"engine_version": 13}])
def test_pending_workflow_first_measured_after_upgrade_preserves_its_dates(
    forven_db: object, snapshot: dict,
) -> None:
    workflow = _workflow()
    plan = _plan()
    with get_db() as conn:
        conn.execute("UPDATE gauntlet_workflows SET settings_snapshot_json=? WHERE id=?",
                     (json.dumps(snapshot), workflow["id"]))
    # Nothing was measured on the old engine, so the rebaseline sweep
    # correctly leaves the original workflow snapshot unchanged.
    assert engine.requeue_stale_engine_artifacts()["reset"] == 0
    pending = store.get_workflow_detail(workflow["id"])["workflow"]
    assert tasks._prior_window_issue(pending, plan) is None
    last = plan.validation_not_before + timedelta(days=1)
    with get_db() as conn:
        for key, end in (("quick_screen", plan.validation_not_before - timedelta(hours=1)),
                         ("confirmation_backtest", last)):
            conn.execute(
                """INSERT INTO backtest_results(result_id,strategy_id,result_type,timeframe,end_date,config_json,metrics_json)
                   VALUES (?,?,'backtest','1h',?,'{"engine_version":14}', '{"status":"succeeded"}')""",
                (key, workflow["strategy_id"], end.isoformat()),
            )
            output = {"research_calendar": plan.as_dict()} if key == "quick_screen" else {}
            conn.execute(
                """UPDATE gauntlet_steps SET status='passed', result_id=?, output_json=?
                   WHERE workflow_id=? AND step_key=?""", (key, json.dumps(output), workflow["id"], key),
            )
    assert _reset(workflow)["prior_observed_close"] == (last + timedelta(hours=1)).isoformat()
    restarted = store.get_workflow_detail(workflow["id"])["workflow"]
    assert tasks._prior_window_issue(restarted, plan)["reason_code"] == "prior_research_overlap"


@pytest.mark.parametrize("proof,metrics,has_end,expected", [
    ({"wfa_verdict": "PASS"}, "{}", True, "prior_research_overlap"),
    ({}, '{"wfa_verdict":"FAIL"}', True, "prior_research_overlap"),
    ({"validation_dataset_fingerprint": "data"}, "{}", True, "prior_research_overlap"),
    ({"wfa_verdict": "FAIL"}, "{}", False, "prior_research_unverified"),
    ({"status": "running", "wfa_verdict": "PASS"}, "bad JSON", True, None),
    ({}, "{}", True, None),
])
def test_legacy_optimizer_counts_a_measured_validation_window_only(
    forven_db: object, proof: dict, metrics: str, has_end: bool, expected: str | None,
) -> None:
    workflow = _workflow()
    plan = _plan()
    config = {
        "engine_version": 13, "status": "succeeded", **proof,
        "selection_window": {"end": (plan.validation_not_before - timedelta(hours=1)).isoformat()},
        "validation_window": {"end": plan.validation_not_before.isoformat() if has_end else None},
    }
    with get_db() as conn:
        conn.execute(
            """INSERT INTO backtest_results(result_id,strategy_id,result_type,timeframe,config_json,metrics_json)
               VALUES ('old-opt',?,'optimization','1h',?,?)""",
            (workflow["strategy_id"], json.dumps(config), metrics),
        )
    issue = tasks._prior_window_issue(workflow, plan)
    assert (issue["reason_code"] if issue else None) == expected


@pytest.mark.parametrize("status", ["passed", "failed_gate", "partial", "queued", "failed", "cancelled", "running"])
def test_reset_preserves_measured_confirmations_only(forven_db: object, status: str) -> None:
    workflow = _dated_screen()
    plan = _plan()
    last = plan.validation_not_before + timedelta(days=2)
    measured = status in {"passed", "failed_gate", "partial"}
    job = "succeeded" if measured else status
    with get_db() as conn:
        conn.execute(
            """INSERT INTO backtest_results(result_id,strategy_id,result_type,timeframe,end_date,config_json,metrics_json)
               VALUES ('confirmation',?,'backtest','4h',?,?,?)""",
            (workflow["strategy_id"], last.isoformat(), json.dumps({"status": job}),
             json.dumps({"end_date": last.isoformat(), "verdict": "FAIL" if status == "failed_gate" else "PASS"})),
        )
        # A coverage hold can retain the measured result in its payload only.
        conn.execute(
            """UPDATE gauntlet_steps SET status=?, result_id=?, error_json=?
               WHERE workflow_id=? AND step_key='confirmation_backtest'""",
            ("blocked_runtime" if status == "partial" else "failed_gate" if status == "failed_gate" else "passed",
             None if status == "partial" else "confirmation", json.dumps({"result_id": "confirmation"}), workflow["id"]),
        )
    expected = last + timedelta(hours=4) if measured else plan.validation_not_before
    assert _reset(workflow)["prior_observed_close"] == expected.isoformat()
    issue = tasks._prior_window_issue(workflow, plan)
    if measured:
        assert issue["reason_code"] == "prior_research_overlap"
    else:
        assert issue is None


def test_optimizer_does_not_spend_its_reserved_window(forven_db: object) -> None:
    workflow = _dated_screen()
    plan = _plan()
    config = _optimizer_config(plan)
    with get_db() as conn:
        conn.execute(
            """INSERT INTO backtest_results(result_id,strategy_id,result_type,timeframe,end_date,config_json,metrics_json)
               VALUES ('opt',?,'optimization','4h',?,?, '{"status":"succeeded"}')""",
            (workflow["strategy_id"], config["validation_window"]["end"], json.dumps(config)),
        )
        conn.execute(
            """UPDATE gauntlet_steps SET status='passed', result_id='opt'
               WHERE workflow_id=? AND step_key='validation_optimization'""", (workflow["id"],),
        )
    assert _reset(workflow)["prior_observed_close"] == plan.validation_not_before.isoformat()
    assert tasks._prior_window_issue(workflow, plan) is None


@pytest.mark.parametrize("calendar", [True, False])
def test_missing_confirmation_uses_original_bound_or_stays_unknown(forven_db: object, calendar: bool) -> None:
    workflow = _dated_screen() if calendar else _workflow()
    with get_db() as conn:
        conn.execute(
            """UPDATE gauntlet_steps SET status='passed', result_id='missing'
               WHERE workflow_id=? AND step_key='confirmation_backtest'""", (workflow["id"],),
        )
    expected = _plan().end_exclusive.isoformat() if calendar else "unverified"
    assert _reset(workflow)["prior_observed_close"] == expected
    assert tasks._prior_window_issue(workflow, _plan())["reason_code"] == (
        "prior_research_overlap" if calendar else "prior_research_unverified"
    )


def test_unused_root_has_no_dates_and_a_failed_receipt_write_rolls_back(forven_db: object) -> None:
    assert "prior_observed_close" not in _reset(_workflow())
    workflow = _dated_screen()
    original = store.get_workflow_detail(workflow["id"])
    with get_db() as conn:
        conn.execute("""CREATE TRIGGER refuse_reset BEFORE INSERT ON gauntlet_events
                        WHEN NEW.event_type='workflow_reset' BEGIN SELECT RAISE(ABORT,'no receipt'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="no receipt"):
        _reset(workflow)
    assert store.get_workflow_detail(workflow["id"]) == original


def test_unmeasured_screen_failure_cannot_spend_any_dates(forven_db: object) -> None:
    workflow = _workflow()
    engine.resume_workflow(workflow["id"], runner=lambda *_: {
        "status": "failed_gate", "merit": False, "reason_code": "dead_market",
    })
    assert "prior_observed_close" not in _reset(workflow)
