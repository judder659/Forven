"""Only an owned, visible validation can publish evidence or affect progression."""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi import HTTPException

from forven import brain
from forven.db import get_db, is_user_active
from forven.gauntlet import engine as gauntlet, tasks, worker
from forven.robustness import engine
from tests.test_gauntlet_queue_integrity import _strategy
from tests.test_gauntlet_worker_ownership import _claimed_worker
from tests.test_pipeline_outcome_integrity import _workflow


def _context(sid: str) -> dict:
    return {"strategy_id": sid, "symbol": "ETH/USDT", "timeframe": "1h"}


def _watch(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    for hook in ("_write_payload_artifact", "_recalculate_robustness_score", "_reconcile_stage_after_validation"):
        monkeypatch.setattr(engine, hook, lambda *args, key=hook: calls.append(key))
    monkeypatch.setattr(engine, "_make_result_id", lambda _: "controlled")
    return calls


def _record() -> tuple[dict, dict]:
    with get_db() as conn:
        row = conn.execute("SELECT config_json, metrics_json FROM backtest_results WHERE result_id='controlled'").fetchone()
    assert row
    return json.loads(row["config_json"]), json.loads(row["metrics_json"])


@pytest.mark.parametrize(("adapter", "api"), [
    ("_run_walk_forward", "walk_forward"),
    ("_run_monte_carlo", "monte_carlo"),
    ("_run_parameter_jitter", "param_jitter"),
    ("_run_cost_stress", "cost_stress"),
    ("_run_regime_split", "regime_split"),
])
def test_gauntlet_adapters_do_not_impersonate_operator_activity_or_jump_the_workflow(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, adapter: str, api: str,
) -> None:
    sid = _strategy()
    effects = _watch(monkeypatch)
    monkeypatch.setattr(engine, f"_prepare_{api}_context", lambda body: _context(sid))
    monkeypatch.setattr(engine, f"_run_{api}_analysis", lambda *a, **kw: {"verdict": "PASS"})
    monkeypatch.setattr(engine, "_model_to_dict", lambda body: {})
    result = getattr(tasks, adapter)(object())
    assert not is_user_active()
    assert result["persisted_result_id"] == "controlled"
    assert effects == ["_write_payload_artifact", "_recalculate_robustness_score"]
    cfg, metrics = _record()
    assert cfg["status"] == "succeeded" and metrics["verdict"] == "PASS"
    assert cfg["source"] == "gauntlet" and worker.owner_is_alive(cfg)


def test_manual_request_keeps_priority_and_valid_results_survive_a_parallel_api_restart(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid = _strategy()
    effects = _watch(monkeypatch)

    def perform() -> dict:
        assert is_user_active()
        engine._cleanup_orphaned_running_jobs()
        cfg, _ = _record()
        assert cfg["status"] == "running"
        assert worker.owner_is_alive(cfg)
        return {"verdict": "PASS"}

    engine._run_inline_result(result_type="walk_forward", context=_context(sid), request_payload={}, runner=perform)
    assert effects == ["_write_payload_artifact", "_recalculate_robustness_score", "_reconcile_stage_after_validation"]


@pytest.mark.parametrize("interruption", ["deleted", "trash", "cancelled", "replaced", "corrected", "parameters"])
def test_late_results_never_replace_an_operator_decision_or_become_current_evidence(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, interruption: str,
) -> None:
    sid = _strategy()
    effects = _watch(monkeypatch)
    saved = []

    def perform() -> dict:
        with get_db() as conn:
            if interruption == "deleted":
                conn.execute("UPDATE backtest_results SET deleted_at=datetime('now') WHERE result_id='controlled'")
            elif interruption == "trash":
                conn.execute("INSERT INTO backtest_result_trash VALUES ('controlled', datetime('now'))")
            elif interruption == "parameters":
                conn.execute("UPDATE strategies SET params=? WHERE id=?", (json.dumps({"changed": True}), sid))
            elif interruption == "corrected":
                conn.execute("UPDATE backtest_results SET metrics_json=? WHERE result_id='controlled'",
                             (json.dumps({"status": "succeeded", "verdict": "FAIL"}),))
            elif interruption == "replaced":
                conn.execute("UPDATE backtest_results SET config_json=json_set(config_json,'$.job_id','other') "
                             "WHERE result_id='controlled'")
            else:
                conn.execute("UPDATE backtest_results SET config_json=json_set(config_json,'$.status','cancelled') "
                             "WHERE result_id='controlled'")
        saved.append(_record())
        return {"verdict": "PASS"}

    with pytest.raises(HTTPException) as conflict:
        engine._run_inline_result(result_type="walk_forward", context=_context(sid), request_payload={}, runner=perform)
    assert conflict.value.status_code == 409
    assert not effects
    if interruption == "parameters":
        cfg, metrics = _record()
        assert cfg["status"] == "failed" and "verdict" not in metrics
        assert "parameters" in cfg["error"]
    else:
        assert _record() == saved[0]


@pytest.mark.parametrize("disposition", ["cancelled", "resubmitted", "valid"])
def test_the_same_worker_claim_must_still_own_the_validation_at_publication(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, disposition: str,
) -> None:
    workflow, step, pending = _claimed_worker(monkeypatch)
    effects = _watch(monkeypatch)

    def perform() -> dict:
        if disposition == "cancelled":
            gauntlet.cancel_workflow(workflow["id"])
        elif disposition == "resubmitted":
            with get_db() as conn:
                conn.execute("UPDATE gauntlet_steps SET output_json=json_set(output_json,'$.background_job_id','new') "
                             "WHERE id=?", (step["id"],))
        return {"verdict": "PASS"}

    def execute(*_: Any) -> dict:
        return engine._run_inline_result(result_type="walk_forward", context=_context(workflow["strategy_id"]),
                                         request_payload={}, runner=perform, source="gauntlet")

    worker._execute(pending["background_job_id"], workflow, step, execute)
    cfg, metrics = _record()
    if disposition == "valid":
        assert cfg["status"] == "succeeded" and metrics["verdict"] == "PASS"
        assert effects == ["_write_payload_artifact", "_recalculate_robustness_score"]
    else:
        assert cfg["status"] == "failed" and "verdict" not in metrics
        assert not effects


@pytest.mark.parametrize("cancelled", [True, False])
def test_a_manual_validation_cannot_promote_past_an_open_or_cancelled_workflow(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, cancelled: bool,
) -> None:
    workflow = _workflow()
    if cancelled:
        gauntlet.cancel_workflow(workflow["id"])
    attempts: list[dict] = []
    monkeypatch.setattr(brain, "transition_stage", lambda **kwargs: attempts.append(kwargs) or {})
    engine._reconcile_stage_after_validation(workflow["strategy_id"])
    assert not attempts


@pytest.mark.parametrize("when", ["pending", "pending_approval", "before_gate", "before_write"])
def test_validation_reconciliation_respects_reviews_and_only_the_lifecycle_runs_the_gate(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, when: str,
) -> None:
    from forven import policy

    sid = _strategy()
    with get_db() as conn:
        conn.execute("""UPDATE strategies SET stage='gauntlet',status='gauntlet',
                        metrics='{"total_trades":42}' WHERE id=?""", (sid,))

    def hold() -> None:
        with get_db() as conn:
            conn.execute("""INSERT INTO approvals(approval_type,target_id,status,created_at,updated_at)
                            VALUES ('promote',?,?,datetime('now'),datetime('now'))""",
                         (sid, "pending_approval" if when == "pending_approval" else "pending"))

    def ready(_: str) -> bool:
        if when == "before_gate":
            hold()
        return True

    evaluations = []

    def gate(*args: Any, **kwargs: Any) -> tuple[bool, str]:
        evaluations.append(args)
        if when == "before_write":
            hold()
        return True, ""

    if when.startswith("pending"):
        hold()
    monkeypatch.setattr(engine, "_has_paper_readiness_artifacts", ready)
    # The configured empty list requires all five grades before a review.
    monkeypatch.setattr(engine, "_collect_succeeded_validation_types", lambda _: {
        "walk_forward", "param_jitter", "monte_carlo", "cost_stress", "regime_split",
    })
    monkeypatch.setattr(policy, "load_pipeline_config", lambda: {"gauntlet": {"required_tests": []}})
    monkeypatch.setattr(policy, "evaluate_promotion", gate)
    monkeypatch.setattr(brain, "evaluate_promotion", gate, raising=False)
    engine._reconcile_stage_after_validation(sid)
    assert len(evaluations) == int(when == "before_write")
    with get_db() as conn:
        assert conn.execute("SELECT stage FROM strategies WHERE id=?", (sid,)).fetchone()[0] == "gauntlet"
        assert conn.execute("SELECT COUNT(*) FROM approvals WHERE target_id=?", (sid,)).fetchone()[0] == 1


@pytest.mark.parametrize("change", ["owner", "metrics", "stage", "approval", "workflow", "none"])
def test_late_score_sync_preserves_the_current_candidate(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    from forven.gauntlet.store import create_or_get_workflow

    sid = _strategy()

    def compute(_: str) -> dict:
        if change == "workflow":
            create_or_get_workflow(strategy_id=sid, settings_snapshot={})
        elif change != "none":
            with get_db() as conn:
                conn.execute({
                    "owner": "UPDATE strategies SET owner='new-owner' WHERE id=?",
                    "metrics": """UPDATE strategies SET metrics='{"edited":true}' WHERE id=?""",
                    "stage": "UPDATE strategies SET stage='live' WHERE id=?",
                    "approval": """INSERT INTO approvals(approval_type,target_id,status,created_at,updated_at)
                                   VALUES ('promote',?,'pending',datetime('now'),datetime('now'))""",
                }[change], (sid,))
        return {"score": 50, "passed": 1, "canonical_total": 2, "avg_margin": 0, "measured_total": 1}

    monkeypatch.setattr(engine, "compute_composite_robustness_score", compute)
    engine._recalculate_robustness_score(sid)
    with get_db() as conn:
        metrics = json.loads(conn.execute("SELECT metrics FROM strategies WHERE id=?", (sid,)).fetchone()[0] or "{}")
    assert ("composite_robustness_score" in metrics) == (change == "none")
    if change == "metrics":
        assert metrics == {"edited": True}
