"""Archive notes and post-mortems must describe the confirmation judged by the gate."""

from __future__ import annotations

import json
from typing import Any

import pytest

from forven import brain
from forven.db import get_db
from forven.engine_provenance import BACKTEST_ENGINE_VERSION
from forven.gauntlet.engine import demote_failed_gate_strategies
from tests.test_pipeline_outcome_integrity import _workflow


_SCREEN = {"sharpe": 1.704, "total_return_pct": 0.17422, "total_trades": 31, "composite_robustness_score": 0}
_CONFIRMATION = {"sharpe": 0.256, "total_return_pct": 0.0168, "total_trades": 51, "max_drawdown_pct": 0.08673}


def _failed_workflow(metrics: dict[str, Any], *, untestable: bool = False) -> str:
    workflow = _workflow()
    sid, wid = workflow["strategy_id"], workflow["id"]
    failure = (
        {"merit": False, "reason_code": "zero_trade", "message": "No usable trades"}
        if untestable else {"message": "Cost stress REJECT with twice the fees and slippage"}
    )
    with get_db() as conn:
        conn.execute(
            "UPDATE strategies SET status='gauntlet',stage='gauntlet',metrics=? WHERE id=?",
            (json.dumps(_SCREEN), sid),
        )
        for result_id, observed in (("confirmed", metrics), ("newer", _SCREEN)):
            conn.execute(
                """INSERT INTO backtest_results
                       (result_id, strategy_id, result_type, symbol, timeframe, metrics_json, config_json, created_at)
                   VALUES (?, ?, 'backtest', 'ETH/USDT', '1h', ?, ?, datetime('now'))""",
                (result_id, sid, json.dumps(observed), json.dumps({"engine_version": BACKTEST_ENGINE_VERSION})),
            )
        conn.execute("UPDATE gauntlet_workflows SET status='failed_gate' WHERE id=?", (wid,))
        conn.execute(
            """UPDATE gauntlet_steps SET status='passed', result_id='confirmed', output_json=?
               WHERE workflow_id=? AND step_key='confirmation_backtest'""",
            (json.dumps({"result_id": "confirmed"}), wid),
        )
        conn.execute(
            """UPDATE gauntlet_steps SET status='failed_gate', error_json=?
               WHERE workflow_id=? AND step_key='paper_promotion_gate'""", (json.dumps(failure), wid),
        )
    return sid


def _archive(sid: str, monkeypatch: pytest.MonkeyPatch) -> tuple[str, dict, list[dict]]:
    tasks: list[dict] = []

    def capture(**kwargs: Any) -> int:
        tasks.append(kwargs["input_data"])
        return 123

    monkeypatch.setattr(brain, "assign_task", capture)
    assert demote_failed_gate_strategies() == 1
    with get_db() as conn:
        row = conn.execute("SELECT stage,metrics,notes FROM strategies WHERE id=?", (sid,)).fetchone()
        event = conn.execute(
            "SELECT reason, details_json FROM strategy_events WHERE strategy_id=? AND to_state='archived'", (sid,),
        ).fetchone()
    assert row["stage"] == "archived" and json.loads(row["metrics"]) == _SCREEN
    assert event["reason"] in row["notes"]
    assert "17.42%" not in row["notes"] and "Robustness" not in row["notes"]
    return event["reason"], json.loads(event["details_json"]), tasks


def test_archive_and_learning_use_bound_confirmation(forven_db: object, monkeypatch: pytest.MonkeyPatch) -> None:
    sid = _failed_workflow({
        **_CONFIRMATION, "scored_window": "whole",
        "in_sample": {"total_trades": 0, "sharpe": 0.0}, "out_of_sample": _CONFIRMATION,
    })
    reason, details, tasks = _archive(sid, monkeypatch)
    assert "Cost stress REJECT" in reason and reason.count("Return 1.68%") == 1
    assert "Sharpe 0.26" in reason and "Trades 51" in reason and "Stability warning" not in reason
    assert details["motion"] == "failure" and details["confirmation_result_id"] == "confirmed"
    assert len(tasks) == 1 and tasks[0]["confirmation_result_id"] == "confirmed"
    assert tasks[0]["failure_reason"] == reason
    assert tasks[0]["failure_metrics"] == pytest.approx({
        "total_return_pct": 1.68, "sharpe": 0.256, "total_trades": 51, "max_drawdown_pct": 8.673,
    })


def test_split_archive_uses_scored_return_and_full_count(forven_db: object, monkeypatch: pytest.MonkeyPatch) -> None:
    sid = _failed_workflow({
        **_SCREEN, "in_sample": {"total_trades": 14},
        "out_of_sample": {"metrics": {"total_return_pct": 1.35, "sharpe": 0.19}, "trades": 12},
    })
    reason, _, tasks = _archive(sid, monkeypatch)
    assert "Return 135.00%" in reason and "Trades 26" in reason
    assert tasks[0]["failure_metrics"] == {"total_return_pct": 135.0, "sharpe": 0.19, "total_trades": 26}


@pytest.mark.parametrize("change", [
    "UPDATE gauntlet_steps SET status='pending' WHERE step_key='confirmation_backtest'",
    """UPDATE gauntlet_steps SET output_json='{"result_id":"newer"}' WHERE step_key='confirmation_backtest'""",
    "UPDATE backtest_results SET deleted_at=datetime('now') WHERE result_id='confirmed'",
    """UPDATE backtest_results SET config_json='{"status":"running"}' WHERE result_id='confirmed'""",
    """UPDATE backtest_results SET config_json='{"what_if":true}' WHERE result_id='confirmed'""",
    "UPDATE backtest_results SET metrics_json='broken' WHERE result_id='confirmed'",
    """UPDATE backtest_results SET metrics_json='{"total_trades":17,"out_of_sample":{"total_trades":0,"sharpe":0}}'
       WHERE result_id='confirmed'""",
])
def test_missing_confirmation_never_borrows_screen_or_newer_result(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    sid = _failed_workflow(_CONFIRMATION)
    with get_db() as conn:
        conn.execute(change)
    reason, details, tasks = _archive(sid, monkeypatch)
    assert "Cost stress REJECT" in reason and "snapshot" not in reason.lower()
    assert not details.get("confirmation_result_id")
    assert tasks[0]["failure_metrics"] == {} and not tasks[0].get("confirmation_result_id")


def test_earlier_failed_step_cannot_claim_a_later_confirmation(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid = _failed_workflow(_CONFIRMATION)
    with get_db() as conn:
        conn.execute("UPDATE gauntlet_steps SET status='pending' WHERE step_key='paper_promotion_gate'")
        conn.execute(
            """UPDATE gauntlet_steps SET status='failed_gate', error_json='{"message":"Optimization failed"}'
               WHERE step_key='validation_optimization'""",
        )
    reason, details, tasks = _archive(sid, monkeypatch)
    assert "Optimization failed" in reason and "snapshot" not in reason.lower()
    assert not details.get("confirmation_result_id") and tasks[0]["failure_metrics"] == {}


def test_untestable_archive_attributes_no_performance(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid = _failed_workflow(_CONFIRMATION, untestable=True)
    reason, details, tasks = _archive(sid, monkeypatch)
    assert "snapshot" not in reason.lower() and not tasks
    assert details["motion"] == "untestable" and not details.get("confirmation_result_id")
