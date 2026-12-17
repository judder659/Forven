"""Aging, execution problems and measured losses have distinct lifecycle outcomes."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from forven import db, evolution
from forven.gauntlet import store
from tests.test_engine_provenance import _insert_result, _strategy


def _idle(stage: str = "quick_screen", *, metrics: object = None) -> str:
    sid = _strategy(stage, name=f"Orphan in {stage}")
    old = (datetime.now(timezone.utc) - timedelta(days=20)).isoformat()
    with db.get_db() as conn:
        conn.execute(
            "UPDATE strategies SET stage=?,status=?,metrics=?,stage_changed_at=?,created_at=?,updated_at=? WHERE id=?",
            (stage, stage, json.dumps(metrics or {}), old, old, old, sid),
        )
        conn.execute("DELETE FROM strategy_events WHERE strategy_id=?", (sid,))
    return sid


def _status(sid: str) -> tuple[str, str]:
    with db.get_db() as conn:
        return tuple(conn.execute("SELECT stage,status_reason FROM strategies WHERE id=?", (sid,)).fetchone())


def _claim(sid: str, reason: str) -> None:
    if reason in {"pending", "running", "blocked_data", "blocked_operator", "blocked_runtime"}:
        wf = store.create_or_get_workflow(strategy_id=sid)
        with db.get_db() as conn:
            conn.execute("UPDATE gauntlet_workflows SET status=? WHERE id=?", (reason, wf["id"]))
    elif reason in {"backtest", "job"}:
        _insert_result(sid, "backtest", result_id="late-result", status="running" if reason == "job" else "succeeded")
    else:
        with db.get_db() as conn:
            if reason == "approval":
                conn.execute("""INSERT INTO approvals (approval_type,target_id,created_at,updated_at)
                             VALUES ('strategy_promotion_approval',?,datetime('now'),datetime('now'))""", (sid,))
            elif reason in {"open", "legacy_open"}:
                conn.execute("""INSERT INTO trades (id,strategy,strategy_id,asset,direction,status,execution_type)
                             VALUES ('position',?,?,'ETH','long','OPEN','paper')""",
                             (sid, sid if reason == "open" else ""))
            elif reason == "task":
                conn.execute("""INSERT INTO agent_tasks (type,strategy_id,status,created_at)
                             VALUES ('backtest',?,'paused_manual',datetime('now','-10 days'))""", (sid,))
            elif reason == "new_task":
                conn.execute("INSERT INTO agent_tasks (type,strategy_id,status) VALUES ('backtest',?,'completed')", (sid,))
            elif reason == "changed":
                conn.execute("UPDATE strategies SET params=? WHERE id=?", ('{"period": 111}', sid))
            elif reason == "new_owner":
                conn.execute("UPDATE strategies SET owner='system' WHERE id=?", (sid,))
            elif reason == "new_stage":
                conn.execute("UPDATE strategies SET stage='paper',status='paper' WHERE id=?", (sid,))
            elif reason == "activity":
                conn.execute("""INSERT INTO strategy_events (strategy_id,from_state,to_state,actor,reason)
                                VALUES (?,'quick_screen','quick_screen','user','reviewed')""", (sid,))
            elif reason == "registration":
                conn.execute("""INSERT INTO agent_tasks (display_id,type,input_data,status)
                             VALUES ('TO1','generate_strategies','{"origin_mode":"autonomous_creation"}','completed')""")
                conn.execute("UPDATE strategies SET origin_task_id='TO1' WHERE id=?", (sid,))
            else:
                pytest.fail(f"unhandled case {reason}")


@pytest.mark.parametrize("change", [
    "pending", "running", "blocked_data", "blocked_operator", "blocked_runtime", "approval", "open", "legacy_open",
    "new_task", "task", "activity", "job", "backtest", "registration", "new_stage", "new_owner", "changed",
])
def test_stale_review_rechecks_ownership_under_writer_lock(forven_db: object, change: str) -> None:
    sid = _idle()
    [before] = evolution.triage_candidates(days=7)
    _claim(sid, change)
    assert not evolution.apply_triage(before, actor="pipeline_sweep")
    if change != "changed":
        assert evolution.triage_candidates(days=7) == []
        evolution._run_stale_cleanup()
    assert _status(sid)[0] == ("paper" if change == "new_stage" else "quick_screen")


@pytest.mark.parametrize("held", ["blocked_operator", "pending", "approval", "open", "task", "registration"])
def test_stale_recovery_and_quality_sweep_leave_claimed_work_intact(forven_db: object, held: str) -> None:
    sid = _idle("gauntlet", metrics={"sharpe": -2., "total_trades": 50, "fitness": 2.})
    _claim(sid, held)
    assert evolution._sweep_pipeline_hygiene()["gauntlet"] == 0
    evolution._run_stale_cleanup()
    assert _status(sid)[0] == "gauntlet"


@pytest.mark.parametrize("stage,metrics,cause", [
    ("gauntlet", {"total_trades": 0}, "no_signal"),
    ("gauntlet", {"total_trades": 2, "fitness": 1.}, "no_signal"),
    ("gauntlet", {"total_trades": 20}, "missing_evidence"),
    ("quick_screen", {}, "missing_evidence"),
    ("quick_screen", {"total_trades": 0}, "no_signal"),
])
def test_no_measurement_does_not_create_loss_feedback(
    forven_db: object, stage: str, metrics: dict, cause: str,
) -> None:
    sid = _idle(stage, metrics=metrics)
    assert evolution._sweep_pipeline_hygiene()[stage] == 1
    state, reason = _status(sid)
    assert state == "archived" and reason.startswith(f"untestable:{cause}:")
    with db.get_db() as conn:
        assert not conn.execute(
            "SELECT 1 FROM agent_tasks WHERE strategy_id=? AND type='post_mortem'", (sid,),
        ).fetchone()


def test_malformed_counts_do_not_archive_or_poison_the_next_candidate(forven_db: object) -> None:
    bad = _idle("gauntlet", metrics={"total_trades": "garbage", "sharpe": -3.})
    measured = _idle("quick_screen", metrics={"total_trades": 55, "sharpe": -2., "total_return_pct": -.2})
    assert evolution._sweep_pipeline_hygiene()["quick_screen"] == 1
    assert _status(bad)[0] == "gauntlet"
    state, reason = _status(measured)
    assert state == "archived" and not (reason or "").startswith("untestable:")


@pytest.mark.parametrize("stage", ["paper", "probation", "live_graduated", "live", "archived"])
def test_orphan_scan_never_archives_a_protected_book(forven_db: object, stage: str) -> None:
    sid = _idle(stage)
    with db.get_db() as conn:
        conn.execute("UPDATE strategies SET type='unknown123', runtime_type='unknown123' WHERE id=?", (sid,))
    assert evolution.triage_candidates() == []
    evolution._sweep_pipeline_hygiene()
    assert _status(sid)[0] == stage


def _record_loss(sid: str, loss: int) -> None:
    from forven import policy

    metrics = {"sharpe": -1., "total_trades": 50, "total_return_pct": -loss / 100}
    with db.get_db() as conn:
        conn.execute("UPDATE strategies SET metrics=? WHERE id=?", (json.dumps(metrics), sid))
    policy._log_gate_rejection_record(
        sid, "quick_screen", policy.GateRejection(f"Negative return {loss}%", "return_reject"), {},
    )


def test_polling_same_observation_is_audited_but_counts_only_once(forven_db: object) -> None:
    sid = _idle()
    for _ in range(7):
        _record_loss(sid, 1)
    with db.get_db() as conn:
        rows = conn.execute("SELECT metrics_snapshot FROM gate_rejections WHERE strategy_id=?", (sid,)).fetchall()
    assert len(rows) == 7
    assert len({json.loads(row[0])["evidence_id"] for row in rows}) == 1
    for loss in range(2, 5):
        _record_loss(sid, loss)
    assert _status(sid)[0] == "quick_screen"
    _record_loss(sid, 5)
    assert _status(sid)[0] == "archived"


@pytest.mark.parametrize("claim", ["approval", "running", "open", "task", "pending", "legacy_approval"])
def test_repeated_independent_losses_do_not_steal_an_active_review(forven_db: object, claim: str) -> None:
    sid = _idle()
    for loss in range(1, 5):
        _record_loss(sid, loss)
    _claim(sid, "approval" if claim == "legacy_approval" else claim)
    if claim == "legacy_approval":
        with db.get_db() as conn:
            conn.execute("UPDATE approvals SET status='pending' WHERE target_id=?", (sid,))
    _record_loss(sid, 5)
    assert _status(sid)[0] == "quick_screen"


@pytest.mark.parametrize("claim", ["changed", "approval", "running", "open", "new_stage"])
def test_terminal_matrix_decision_cannot_overwrite_a_newer_claim(forven_db: object, claim: str) -> None:
    sid = _idle(metrics={"total_trades": 45, "sharpe": -1., "total_return_pct": -.08})
    with db.get_db() as conn:
        token = evolution.review(conn.execute("SELECT * FROM strategies WHERE id=?", (sid,)).fetchone())
    _claim(sid, claim)
    assert not evolution._archive_terminal_quick_screen_gate_failure(
        sid, "Quick screen reject: whole-window return -8% < 0%", cleanup_review=token,
    )
    assert _status(sid)[0] == ("paper" if claim == "new_stage" else "quick_screen")


def test_repeated_identical_message_on_different_days_is_one_attempt(forven_db: object) -> None:
    sid = _idle()
    with db.get_db() as conn:
        for day in range(1, 6):
            conn.execute(
                """INSERT INTO strategy_events(strategy_id,from_state,to_state,actor,reason,created_at)
                   VALUES (?,'quick_screen','quick_screen','system',?,datetime('now',?))""",
                (sid, "Gate failure: Measured drawdown too high", f"-{day} day"),
            )
    assert evolution._merit_attempts(sid, 3) == 1


def test_zero_trade_archive_is_not_merit_feedback(forven_db: object) -> None:
    sid = _idle()
    assert evolution._archive_terminal_quick_screen_gate_failure(sid, "Quick screen reject: zero trades")
    assert _status(sid)[1].startswith("untestable:zero_trade:")
