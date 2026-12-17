"""A late or cancelled validation cannot write over a newer strategy."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from forven import brain, db
from forven.gauntlet import engine, tasks, worker
from tests.test_committed_backtest_sync import _measurements, _row
from tests.test_gauntlet_queue_integrity import _workflow


def _supersede(w: dict, step: dict, action: str) -> None:
    if action == "cancel":
        engine.cancel_workflow(w["id"], actor="operator")
        return
    with db.get_db() as conn:
        if action == "edit":
            conn.execute(
                "UPDATE strategies SET params=?, metrics=? WHERE id=?",
                (json.dumps({"period": 17}), json.dumps({"observed": 21}), w["strategy_id"]),
            )
        elif action == "reclaim":
            # The drain-exempt retry path can reset attempt_count to one.
            conn.execute("UPDATE gauntlet_steps SET started_at='2029-01-01' WHERE id=?", (step["id"],))
        else:
            raise ValueError(action)


@pytest.mark.parametrize("action", ["cancel", "reclaim"])
@pytest.mark.parametrize("kind", ["winner", "market"])
def test_old_attempt_cannot_replace_the_current_market_or_metrics(
    forven_db: object, action: str, kind: str,
) -> None:
    w = _workflow()
    sid = w["strategy_id"]
    step = engine.claim_next_step(w["id"])
    assert step
    _supersede(w, step, action)
    before = _row(sid)
    with worker.validation_attempt(step):
        if kind == "winner":
            tasks._persist_quick_screen_winner(sid, "4h", _measurements())
        else:
            tasks._persist_strategy_symbol(sid, "ETH")
    assert _row(sid) == before


@pytest.mark.parametrize("action", ["edit", "cancel", "reclaim"])
@pytest.mark.parametrize("kind", ["selection", "optimized_defaults"])
def test_optimizer_cannot_overwrite_concurrent_user_edits_or_superseded_attempts(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, action: str, kind: str,
) -> None:
    w = _workflow()
    sid = w["strategy_id"]
    if kind == "optimized_defaults":
        from tests.test_gauntlet_research_calendar import seed_selection_history

        seed_selection_history(w, monkeypatch)
    step = engine.claim_next_step(w["id"])
    assert step
    reviewed = []

    def select(**kwargs: object) -> dict:
        _supersede(w, step, action)
        reviewed.append(_row(sid))
        return {"chosen": None, "n_candidates": 4, "n_eligible": 3}

    def apply(**kwargs: object) -> dict:
        select()
        kwargs["write_fn"](SimpleNamespace(as_record=lambda: {"accepted": True}))
        return {"applied": True}

    monkeypatch.setattr(tasks, "_execution_profile_selection_enabled", lambda: True)
    monkeypatch.setattr(tasks, "_workflow_optimization_windows", lambda _: (
        {"start": "2025-01-01", "end": "2025-05-01"}, {"start": "2025-05-02", "end": "2025-10-01"},
    ))
    monkeypatch.setattr("forven.strategies.execution_selection.select_execution_profile", select)
    monkeypatch.setattr("forven.strategies.optimization_acceptance.apply_optimized_params_if_accepted", apply)
    with worker.validation_attempt(step), pytest.raises(RuntimeError, match="changed|superseded"):
        if kind == "selection":
            tasks._select_and_persist_execution_profile(w, sid)
        else:
            tasks.run_apply_optimized_defaults(w, step)
    assert reviewed == [_row(sid)]


@pytest.mark.parametrize("action", ["edit", "cancel", "reclaim"])
@pytest.mark.parametrize("approval_required", [True, False])
def test_late_gate_pass_cannot_promote_or_request_approval_for_stale_attempt(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, action: str, approval_required: bool,
) -> None:
    w = _workflow()
    sid = w["strategy_id"]
    step = engine.claim_next_step(w["id"])
    assert step
    with db.get_db() as conn:
        conn.execute("UPDATE strategies SET stage='gauntlet',status='gauntlet',metrics=? WHERE id=?",
                     (json.dumps(_measurements()), sid))

    def finish_gate(*args: object, **kwargs: object) -> tuple[bool, str]:
        _supersede(w, step, action)
        return True, "measurement completed"

    monkeypatch.setattr(brain, "evaluate_promotion", finish_gate)
    monkeypatch.setattr("forven.strategies.execution_contract.capture_confirmation",
                        lambda *a: {"verified": True})
    monkeypatch.setattr(brain, "_requires_operator_promotion_approval", lambda *a: approval_required)
    with worker.validation_attempt(step):
        result = brain.transition_stage(strategy_id=sid, target_stage="paper", actor="gauntlet_workflow",
                                        reason="validation completed")
    assert result.get("reason_code") == "stale_validation"
    assert _row(sid)["stage"] == "gauntlet"
    with db.get_db() as conn:
        assert not conn.execute("SELECT 1 FROM approvals WHERE target_id=?", (sid,)).fetchone()
