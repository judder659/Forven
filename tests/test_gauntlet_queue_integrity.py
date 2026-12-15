"""A queue scan must not outrank an operator decision or newer work."""

from __future__ import annotations

import json
from typing import Any

import pytest

from forven.db import create_strategy_container, get_db
from forven.gauntlet import engine
from forven.gauntlet.store import create_or_get_workflow, get_workflow_detail


def _strategy() -> str:
    with get_db() as conn:
        sid, _, _ = create_strategy_container(
            conn=conn, name="Queue integrity", type_="rsi_momentum",
            symbol="ETH/USDT", timeframe="1h", params={}, stage="quick_screen",
        )
    return sid


def _workflow() -> dict[str, Any]:
    return create_or_get_workflow(strategy_id=_strategy(), created_by="pytest")


@pytest.mark.parametrize("attempts", [1, 8])
def test_operator_cancel_between_scan_and_write_wins(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, attempts: int,
) -> None:
    workflow = _workflow()
    step = engine.claim_next_step(workflow["id"])
    assert step is not None
    engine.block_step(step["id"], "blocked_runtime", message="offline")
    with get_db() as conn:
        conn.execute(
            "UPDATE gauntlet_steps SET attempt_count=?, updated_at='2000-01-01' WHERE id=?",
            (attempts, step["id"]),
        )
    classify = engine._step_block_reason_code

    def operator_cancel(error: object) -> str:
        engine.cancel_workflow(workflow["id"], actor="operator")
        return classify(error)

    monkeypatch.setattr(engine, "_step_block_reason_code", operator_cancel)
    sweep = engine.requeue_retryable_blocked_steps if attempts == 1 else engine.drain_exhausted_blocked_steps
    assert sweep() == 0
    detail = get_workflow_detail(workflow["id"])
    assert detail["workflow"]["status"] == "cancelled"
    assert all(step["status"] == "cancelled" for step in detail["steps"])
    assert engine.claim_next_step(workflow["id"]) is None


@pytest.mark.parametrize("status", ["cancelled", "failed_gate"])
def test_terminal_high_score_does_not_spend_backfill_slot(forven_db: object, status: str) -> None:
    first = _workflow()
    if status == "cancelled":
        engine.cancel_workflow(first["id"], actor="operator")
    else:
        engine.resume_workflow(first["id"], runner=lambda *_: {"status": "failed_gate"})
    with get_db() as conn:
        conn.execute(
            "UPDATE strategies SET metrics=? WHERE id=?",
            (json.dumps({"sharpe": 3.1}), first["strategy_id"]),
        )
    missing = _strategy()
    assert engine.backfill_missing_quick_screen_workflows(limit=1) == 1
    assert get_workflow_detail(first["id"])["workflow"]["status"] == status
    with get_db() as conn:
        assert conn.execute(
            "SELECT status FROM gauntlet_workflows WHERE strategy_id=?", (missing,)
        ).fetchone()["status"] == "pending"


def test_stale_attempt_does_not_refresh_new_lease_or_terminal_time(forven_db: object) -> None:
    workflow = _workflow()
    step = engine.claim_next_step(workflow["id"])
    assert step is not None
    cancelled = engine.cancel_workflow(workflow["id"], actor="operator")
    for operation in ("complete", "block"):
        options = {"expected_attempt": step["attempt_count"], "expected_started_at": step["started_at"]}
        if operation == "complete":
            engine.complete_step(step["id"], {"status": "passed"}, **options)
        else:
            engine.block_step(step["id"], "failed_gate", message="late result", **options)
        assert get_workflow_detail(workflow["id"])["workflow"] == cancelled


def test_prior_definition_failure_does_not_archive_current_run(forven_db: object) -> None:
    old = _workflow()
    engine.resume_workflow(old["id"], runner=lambda *_: {
        "status": "failed_gate", "message": "stale verdict", "reason_code": "zero_trade", "merit": False,
    })
    with get_db() as conn:
        conn.execute(
            "UPDATE gauntlet_workflows SET definition_version=definition_version-1 WHERE id=?", (old["id"],)
        )
    current = create_or_get_workflow(strategy_id=old["strategy_id"])
    assert current["id"] != old["id"]
    assert engine.demote_failed_gate_strategies() == 0
    assert engine.claim_next_step(current["id"]) is not None


@pytest.mark.parametrize("merit", [False, True])
@pytest.mark.parametrize("change", ["paper", "restarted"])
def test_archive_rechecks_failure_after_ownership_changes(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, merit: bool, change: str,
) -> None:
    from forven import brain

    workflow = _workflow()
    engine.resume_workflow(workflow["id"], runner=lambda *_: {
        "status": "failed_gate", "message": "screen ended", "merit": merit,
    })
    transition = brain.transition_stage

    def change_before_writer(**kwargs: Any) -> dict:
        if change == "paper":
            with get_db() as conn:
                conn.execute(
                    "UPDATE strategies SET stage='paper',status='paper' WHERE id=?", (workflow["strategy_id"],)
                )
        else:
            engine.restart_workflow_with_current_settings(
                workflow["strategy_id"], created_by="operator", reason="review current data",
            )
        return transition(**kwargs)

    monkeypatch.setattr(brain, "transition_stage", change_before_writer)
    assert engine.demote_failed_gate_strategies() == 0
    with get_db() as conn:
        stage = conn.execute("SELECT stage FROM strategies WHERE id=?", (workflow["strategy_id"],)).fetchone()[0]
        assert stage == ("paper" if change == "paper" else "quick_screen")
        assert not conn.execute("SELECT 1 FROM strategy_events WHERE to_state='archived'").fetchone()


def test_dead_market_scan_counts_eligible_rows_and_respects_limit(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.dataeng import dead_markets
    from forven.gauntlet.recovery import resolve_dead_market_blocks
    from tests.test_dead_markets import _blocked_on_stale_data

    monkeypatch.setattr(dead_markets, "dead_market_index", lambda: {("MATIC-USDT", "4h"): "delisted"})
    waiting = _blocked_on_stale_data("BTC/USDT", "4h")
    first = _blocked_on_stale_data("MATIC/USDT", "4h")
    second = _blocked_on_stale_data("MATIC/USDT", "4h")
    assert resolve_dead_market_blocks(limit=1) == {"archived_dead_market": 1}
    assert get_workflow_detail(first["id"])["workflow"]["status"] == "cancelled"
    assert get_workflow_detail(second["id"])["workflow"]["status"] == "blocked_data"
    assert get_workflow_detail(waiting["id"])["workflow"]["status"] == "blocked_data"


def test_history_verdict_cannot_archive_a_step_retried_during_scan(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import brain
    from forven.gauntlet.recovery import resolve_evidence_blocks

    workflow = _workflow()
    step = engine.claim_next_step(workflow["id"])
    assert step is not None
    engine.block_step(
        step["id"], "blocked_data", message="insufficient history", retryable=False,
        payload={"reason_code": "insufficient_evidence"},
    )
    transition = brain.transition_stage

    def retry_before_writer(**kwargs: Any) -> dict:
        engine.retry_step(step["id"], actor="operator")
        return transition(**kwargs)

    monkeypatch.setattr(brain, "transition_stage", retry_before_writer)
    assert resolve_evidence_blocks()["archived_untestable"] == 0
    assert get_workflow_detail(workflow["id"])["steps"][0]["status"] == "queued"


def test_definition_upgrade_does_not_undo_an_operator_cancellation(forven_db: object) -> None:
    old = _workflow()
    engine.cancel_workflow(old["id"], actor="operator")
    with get_db() as conn:
        conn.execute("UPDATE gauntlet_workflows SET definition_version=definition_version-1 WHERE id=?", (old["id"],))
    assert engine.backfill_missing_quick_screen_workflows() == 0
    assert engine.list_active_workflow_ids() == []


def test_measured_gate_failure_is_archived_with_evidence_without_force(forven_db: object) -> None:
    workflow = _workflow()
    engine.resume_workflow(workflow["id"], runner=lambda *_: {
        "status": "failed_gate", "message": "profit factor 0.73 < 1.05",
    })
    assert engine.demote_failed_gate_strategies() == 1
    with get_db() as conn:
        event = conn.execute(
            "SELECT details_json FROM strategy_events WHERE strategy_id=? AND to_state='archived'",
            (workflow["strategy_id"],),
        ).fetchone()
        assert json.loads(event["details_json"])["force"] is False
