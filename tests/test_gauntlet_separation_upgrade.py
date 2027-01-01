"""An engine upgrade cannot make previously observed bars independent."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from forven.db import get_db, kv_get
from forven.engine_provenance import BACKTEST_ENGINE_VERSION
from forven.gauntlet import engine, store, tasks
from forven.routers.gauntlet import retry_gauntlet_step
from tests.test_engine_provenance import _insert_result, _strategy
from tests.test_gauntlet_research_calendar import _plan


def _old_workflow(end: str | None, *, archived: bool = False) -> tuple[dict, dict]:
    sid = _strategy(stage="archived" if archived else "gauntlet")
    wf = store.create_or_get_workflow(strategy_id=sid, settings_snapshot={"engine_version": 13})
    steps = {step["step_key"]: step for step in store.get_workflow_detail(wf["id"])["steps"]}
    _insert_result(sid, "backtest", result_id="old-screen", engine_version=13)
    store.update_step_status(steps["quick_screen"]["id"], "passed", result_id="old-screen")
    with get_db() as conn:
        conn.execute("UPDATE backtest_results SET end_date=? WHERE result_id='old-screen'", (end,))
        if archived:
            conn.execute("UPDATE gauntlet_workflows SET status='failed_gate' WHERE id=?", (wf["id"],))
    return wf, steps


def test_separation_upgrade_does_not_reopen_an_archive(forven_db: object) -> None:
    wf, _ = _old_workflow(None, archived=True)
    sid = wf["strategy_id"]
    _insert_result(sid, "walk_forward", result_id="old-wfa", engine_version=13, verdict="FAIL")
    before = store.get_workflow_detail(wf["id"])
    assert engine.requeue_stale_engine_artifacts()["revived"] == 0
    assert store.get_workflow_detail(wf["id"]) == before
    assert kv_get(engine._engine_rebaseline_marker_key(sid)) is None
    with get_db() as conn:
        assert conn.execute("SELECT stage FROM strategies WHERE id=?", (sid,)).fetchone()[0] == "archived"


@pytest.mark.parametrize("confirmation", ["unused", "used", "during_probe"])
def test_archive_revival_requires_unused_confirmation_dates(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, confirmation: str,
) -> None:
    sid = _strategy(stage="archived")
    wf = store.create_or_get_workflow(strategy_id=sid, settings_snapshot={"engine_version": 14})
    steps = {s["step_key"]: s for s in store.get_workflow_detail(wf["id"])["steps"]}
    _insert_result(sid, "walk_forward", result_id="old-wfa", engine_version=14, verdict="FAIL")
    with get_db() as conn:
        conn.execute("UPDATE gauntlet_workflows SET status='failed_gate' WHERE id=?", (wf["id"],))

    def record_screen(overlap: bool) -> None:
        # The adapter's last observation is dated Jan 1, inclusive. A
        # confirmation reserve starting Jan 2 is still entirely unused.
        boundary = datetime(2026, 1, 2, tzinfo=timezone.utc)
        plan = _plan() if overlap else replace(_plan(), validation_not_before=boundary)
        store.update_step_status(steps["quick_screen"]["id"], "passed", output={"research_calendar": plan.as_dict()})

    probes: list[str] = []

    def probe(strategy_id: str) -> None:
        probes.append(strategy_id)
        if confirmation == "during_probe":
            record_screen(True)

    record_screen(confirmation == "used")
    monkeypatch.setattr(engine, "_strategy_reproducibly_crashes", probe)
    revived = confirmation == "unused"
    assert engine.requeue_stale_engine_artifacts()["revived"] == int(revived)
    assert probes == ([] if confirmation == "used" else [sid])
    assert bool(kv_get(engine._engine_rebaseline_marker_key(sid))) == revived
    with get_db() as conn:
        stage = conn.execute("SELECT stage FROM strategies WHERE id=?", (sid,)).fetchone()[0]
        assert stage == ("quick_screen" if revived else "archived")
    if not revived:
        detail = store.get_workflow_detail(wf["id"])
        assert detail["workflow"]["status"] == "failed_gate"
        assert not any(event["event_type"] == "workflow_reset" for event in detail["events"])


def test_manual_reentry_uses_a_new_date_but_preserves_the_old_measurement(forven_db: object) -> None:
    calendar = _plan()
    wf, _ = _old_workflow(calendar.validation_not_before.isoformat())
    engine.restart_workflow_with_current_settings(wf["strategy_id"], created_by="operator", reason="recheck")
    restarted = store.get_workflow_detail(wf["id"])["workflow"]
    assert restarted["created_at"] > wf["created_at"]
    assert tasks._prior_window_issue(restarted, calendar)["reason_code"] == "prior_research_overlap"


def test_automatic_reset_preserves_a_pending_strategy_approval(forven_db: object) -> None:
    wf, _ = _old_workflow(None)
    with get_db() as conn:
        conn.execute(
            """INSERT INTO approvals (approval_type, target_id, created_at, updated_at)
               VALUES ('strategy_promotion_approval', ?, datetime('now'), datetime('now'))""", (wf["strategy_id"],),
        )
    before = store.get_workflow_detail(wf["id"])
    assert engine.requeue_stale_engine_artifacts()["reset"] == 0
    assert store.get_workflow_detail(wf["id"]) == before
    assert kv_get(engine._engine_rebaseline_marker_key(wf["strategy_id"])) is None


@pytest.mark.parametrize("end,code", [
    ("overlap", "prior_research_overlap"), (None, "prior_research_unverified"),
    ("malformed", "prior_research_unverified"), ("missing", "prior_research_unverified"),
])
def test_prior_screen_survives_reset_and_stops_before_scoring(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, end: str | None, code: str,
) -> None:
    calendar = _plan()
    wf, steps = _old_workflow(calendar.validation_not_before.isoformat() if end == "overlap" else end)
    assert engine.requeue_stale_engine_artifacts()["reset"] == 1
    wf = store.get_workflow_detail(wf["id"])["workflow"]
    if end == "missing":
        with get_db() as conn:
            conn.execute("DELETE FROM backtest_results WHERE result_id='old-screen'")
    monkeypatch.setattr(tasks, "_plan_screen", lambda *_: calendar)
    monkeypatch.setattr("forven.dataeng.coverage.ensure_coverage", lambda *_: pytest.fail("started scoring"))
    outcome = tasks.run_quick_screen(wf, steps["quick_screen"])
    assert outcome["reason_code"] == code
    assert outcome["status"] == "blocked_operator" and not outcome["merit"] and not outcome["retryable"]
    assert engine.demote_failed_gate_strategies() == 0


def test_measured_close_includes_the_last_bar_and_ignores_failed_jobs(forven_db: object) -> None:
    calendar = _plan()
    last_bar = calendar.validation_not_before - timedelta(hours=1)
    wf, _ = _old_workflow(last_bar.isoformat())
    _insert_result(wf["strategy_id"], "optimization", result_id="interrupted", engine_version=13, status="failed")
    assert tasks._prior_window_issue(wf, calendar) is None
    # A prior timeframe comparison is research too, even if the screen winner ended earlier.
    _insert_result(wf["strategy_id"], "timeframe_coverage", result_id="comparison", engine_version=13)
    with get_db() as conn:
        conn.execute("UPDATE backtest_results SET end_date=?, timeframe='4h' WHERE result_id='comparison'",
                     (last_bar.isoformat(),))
    assert tasks._prior_window_issue(wf, calendar)["reason_code"] == "prior_research_overlap"


def test_an_early_operator_retry_cannot_bypass_the_history_check(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calendar = _plan()
    wf, steps = _old_workflow(calendar.validation_not_before.isoformat())
    assert engine.requeue_stale_engine_artifacts()["reset"] == 1
    screen_id = steps["quick_screen"]["id"]
    monkeypatch.setattr(tasks, "_plan_screen", lambda *_: calendar)
    coverage = []
    monkeypatch.setattr("forven.dataeng.coverage.ensure_coverage",
                        lambda *args: coverage.append(args) or {"status": "backfilling"})
    for _ in range(2):
        current = store.get_workflow_detail(wf["id"])["workflow"]
        issue = tasks.run_quick_screen(current, steps["quick_screen"])
        assert issue["reason_code"] == "prior_research_overlap"
        engine.block_step(screen_id, issue["status"], message=issue["message"], payload=issue)
        assert engine.requeue_retryable_blocked_steps() == 0
        retry_gauntlet_step(screen_id)
    assert not coverage
    calendar = replace(calendar, validation_not_before=calendar.validation_not_before + timedelta(days=1))
    current = store.get_workflow_detail(wf["id"])["workflow"]
    assert tasks.run_quick_screen(current, steps["quick_screen"])["reason_code"] == "awaiting_data_backfill"
    assert len(coverage) == 1


def test_old_inflight_screen_must_restart_at_the_root_before_any_live_gate_read(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calendar = _plan()
    last_bar = calendar.validation_not_before - timedelta(hours=1)
    wf, steps = _old_workflow(last_bar.isoformat())
    monkeypatch.setattr(tasks, "run_timeframe_sweep", lambda *_: pytest.fail("continued an untracked screen"))
    monkeypatch.setattr("forven.gauntlet.status.get_strategy_gauntlet_status", lambda *_args, **_kw: pytest.fail(
        "reached the paper gate and held-back budget"
    ))
    assert tasks.run_step(wf, steps["timeframe_sweep"])["reason_code"] == "prior_research_unverified"
    gate = steps["paper_promotion_gate"]
    issue = tasks.run_paper_promotion_gate(wf, gate)
    assert issue["reason_code"] == "prior_research_unverified"
    engine.block_step(gate["id"], issue["status"], message=issue["message"], payload=issue)
    with pytest.raises(ValueError, match="not retryable"):
        engine.retry_step(gate["id"])
    restarted = retry_gauntlet_step(gate["id"])["step"]
    assert restarted["step_key"] == "quick_screen"
    detail = store.get_workflow_detail(wf["id"])
    assert all(step["status"] == "pending" and step["result_id"] is None for step in detail["steps"])
    new = detail["workflow"]
    assert new["created_at"] > wf["created_at"]
    assert json.loads(new["settings_snapshot_json"])["engine_version"] == BACKTEST_ENGINE_VERSION
    assert tasks._prior_window_issue(new, calendar) is None


@pytest.mark.parametrize("hold", ["pending_approval", "blocked_operator", "paper"])
def test_restart_cannot_displace_other_reviews_or_reopen_paper(forven_db: object, hold: str) -> None:
    wf, steps = _old_workflow(None)
    step_id = steps["timeframe_sweep"]["id"]
    engine.block_step(step_id, "blocked_operator", message="history", payload={"reason_code": "prior_research_overlap"})
    with get_db() as conn:
        if hold == "pending_approval":
            conn.execute(
                """INSERT INTO approvals (approval_type, target_id, created_at, updated_at)
                   VALUES ('promotion', ?, datetime('now'), datetime('now'))""", (wf["strategy_id"],),
            )
        elif hold == "blocked_operator":
            conn.execute("UPDATE gauntlet_steps SET status=? WHERE id=?", (hold, steps["paper_promotion_gate"]["id"]))
        else:
            conn.execute("UPDATE strategies SET stage=? WHERE id=?", (hold, wf["strategy_id"]))
    before = store.get_workflow_detail(wf["id"])
    with pytest.raises(ValueError, match="outstanding holds"):
        engine.retry_step(step_id, actor="operator")
    assert store.get_workflow_detail(wf["id"]) == before


@pytest.mark.parametrize("history", ["creator", "reset"])
@pytest.mark.parametrize("period,code", [
    ("earlier", None), ("same", None), ("later", "prior_research_overlap"),
    ("corrupt", "prior_research_unverified"),
])
def test_changing_the_calendar_does_not_reclaim_inspected_history(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, history: str, period: str, code: str | None,
) -> None:
    from forven import strategy_creation

    calendar = _plan()
    strategy_id = _strategy(stage="quick_screen")
    wf = store.create_or_get_workflow(strategy_id=strategy_id)
    close = calendar.validation_not_before + timedelta(hours={"earlier": -1, "same": 0, "later": 1}.get(period, 0))

    def seen(task_id: str) -> object:
        assert task_id == "TASK-CREATOR-1"
        if period == "corrupt":
            raise ValueError("unusable research receipt")
        return close

    with get_db() as conn:
        if history == "creator":
            conn.execute("UPDATE strategies SET origin_task_id=? WHERE id=?", ("TASK-CREATOR-1", strategy_id))
            monkeypatch.setattr(strategy_creation, "observed_selection_end", seen)
        else:
            receipt = {"prior_observed_close": "unverified" if period == "corrupt" else close.isoformat()}
            conn.execute(
                """INSERT INTO gauntlet_events (workflow_id,event_type,payload_json,created_at)
                   VALUES (?, 'workflow_reset', ?, datetime('now'))""", (wf["id"], json.dumps(receipt)),
            )
    outcome = tasks._prior_window_issue(wf, calendar)
    if code:
        assert outcome["reason_code"] == code
        assert outcome["status"] == "blocked_operator" and outcome["merit"] is False
    else:
        assert outcome is None
