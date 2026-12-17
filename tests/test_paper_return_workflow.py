"""The operator's return to Gauntlet must leave one usable, auditable workflow."""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta

import pytest

from forven import evolution, paper_revalidation, strategy_lifecycle
from forven.db import get_db, kv_set
from forven.engine_provenance import BACKTEST_ENGINE_VERSION
from forven.gauntlet import store, tasks
from tests.test_archive_requeue_atomicity import _archive, _SID, _snapshot
from tests.test_gauntlet_research_calendar import _plan


def _paper(*, missing: bool = False) -> str:
    wid = _archive(no_workflow=missing)
    with get_db() as conn:
        conn.execute(
            """UPDATE strategies SET stage='paper',status='paper',owner='risk-manager',
               stage_changed_at=datetime('now','-30 days'),
               status_reason=NULL,verdict='PASS' WHERE id=?""", (_SID,),
        )
        if not missing:
            conn.execute("UPDATE gauntlet_workflows SET status='passed' WHERE id=?", (wid,))
            conn.execute(
                """UPDATE gauntlet_steps SET status=CASE WHEN step_key='validation_optimization'
                   THEN 'skipped' ELSE 'passed' END WHERE workflow_id=?""", (wid,),
            )
    return wid


@pytest.mark.parametrize("last_slot_taken", [False, True])
def test_paper_returns_respect_available_gauntlet_capacity(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, last_slot_taken: bool,
) -> None:
    from forven import lab_features

    _paper()
    before = _snapshot()
    kv_set("pipeline:wip_cap:gauntlet", 1)

    def take_slot() -> None:
        with get_db() as conn:
            conn.execute("""INSERT INTO strategies(id,name,type,symbol,stage,status)
                             VALUES ('other','Other','rsi_momentum','ETH/USDT','gauntlet','gauntlet')""")

    if last_slot_taken:
        original = lab_features.check_stage_wip_capacity
        reservations = []

        def check(*args: object, **kwargs: object) -> tuple[bool, int, int | None, str]:
            result = original(*args, **kwargs)
            if not reservations:
                assert result[0]
                take_slot()
                reservations.append(True)
            return result

        monkeypatch.setattr(lab_features, "check_stage_wip_capacity", check)
    else:
        take_slot()
    result = strategy_lifecycle.batch_transition_strategies([_SID], "gauntlet", "Review paper evidence")
    assert not result["transitioned"] and result["failed"][0]["reason_code"] == "wip_cap_exceeded"
    row, workflows = _snapshot()
    assert workflows == before[1]
    audit = json.loads(row.pop("audit_summary"))
    assert audit[-1]["event"] == "stage_transition_blocked"
    assert audit[-1]["requested_to"] == "gauntlet"
    assert row == {k: v for k, v in before[0].items() if k != "audit_summary"}
    with get_db() as conn:
        assert conn.execute("SELECT count(*) FROM gate_rejections WHERE strategy_id=?", (_SID,)).fetchone()[0] == 0
    kv_set("pipeline:wip_cap:gauntlet", 2)
    result = strategy_lifecycle.batch_transition_strategies([_SID], "gauntlet", "Review paper evidence")
    assert result["transitioned"] == [_SID]


@pytest.mark.parametrize("mode", ["current", "older", "missing"])
def test_paper_return_starts_one_current_workflow_and_preserves_observed_history(
    forven_db: object, mode: str,
) -> None:
    wid = _paper(missing=mode == "missing")
    if mode == "older":
        with get_db() as conn:
            conn.execute("DELETE FROM gauntlet_workflows WHERE id=?", (f"{_SID}-old",))
            conn.execute("UPDATE gauntlet_workflows SET definition_version=definition_version-1 WHERE id=?", (wid,))
    outcome = strategy_lifecycle.batch_transition_strategies([_SID], "gauntlet", "Review paper evidence")
    assert outcome["transitioned"] == [_SID]
    row, _ = _snapshot()
    assert row["stage"] == "gauntlet"
    assert json.loads(row["metrics"]) == {evolution.REQUEUE_STALE_METRICS_KEY: row["stage_changed_at"]}
    assert row["verdict"] is None
    with get_db() as conn:
        active = conn.execute(
            "SELECT id,settings_snapshot_json FROM gauntlet_workflows WHERE strategy_id=? AND status='pending'",
            (_SID,),
        ).fetchall()
        assert len(active) == 1
        restarted = active[0]["id"]
        assert (wid == restarted) == (mode == "current")
        settings = json.loads(active[0]["settings_snapshot_json"])
        assert settings["engine_version"] == BACKTEST_ENGINE_VERSION
        assert "marker" not in settings and settings["quick_screen"] and settings["gauntlet"]
        assert not conn.execute(
            "SELECT 1 FROM gauntlet_steps WHERE workflow_id=? AND (result_id IS NOT NULL OR attempt_count>0)",
            (restarted,),
        ).fetchone()
    if mode != "missing":
        workflow = store.get_workflow_detail(restarted)["workflow"]
        assert tasks._prior_window_issue(workflow, _plan())["reason_code"] == "prior_research_overlap"


def test_missing_optimization_dates_cannot_be_reused_as_fresh_research(forven_db: object) -> None:
    wid = _paper()
    with get_db() as conn:
        conn.execute(
            "UPDATE gauntlet_steps SET status='passed' WHERE workflow_id=? AND step_key='validation_optimization'",
            (wid,),
        )
    assert strategy_lifecycle.batch_transition_strategies([_SID], "gauntlet", "Review admission")["ok"]
    workflow = store.get_workflow_detail(wid)["workflow"]
    assert tasks._prior_window_issue(workflow, _plan())["reason_code"] == "prior_research_unverified"


@pytest.mark.parametrize("table", ["gauntlet_events", "gauntlet_steps", "strategies", "strategy_events"])
def test_paper_return_rolls_back_on_write_failure_and_can_retry(forven_db: object, table: str) -> None:
    _paper()
    before = _snapshot()
    verb = "INSERT" if table.endswith("events") else "UPDATE"
    with get_db() as conn:
        conn.execute(f"""CREATE TRIGGER interrupt_return BEFORE {verb} ON {table}
                         BEGIN SELECT RAISE(ABORT,'return interrupted'); END""")
    result = strategy_lifecycle.batch_transition_strategies([_SID], "gauntlet", "Review admission")
    assert result["failed"] and "return interrupted" in result["failed"][0]["error"]
    assert _snapshot() == before
    with get_db() as conn:
        conn.execute("DROP TRIGGER interrupt_return")
    assert strategy_lifecycle.batch_transition_strategies([_SID], "gauntlet", "Retry")["ok"]


@pytest.mark.parametrize("hold", ["step", "active", "replay", "superseded"])
def test_paper_return_preserves_unresolved_workflows(forven_db: object, hold: str) -> None:
    wid = _paper()
    with get_db() as conn:
        if hold == "step":
            conn.execute("DELETE FROM gauntlet_steps WHERE workflow_id=? AND step_key='quick_screen'", (wid,))
        elif hold == "active":
            conn.execute("UPDATE gauntlet_steps SET status='running' WHERE workflow_id=?", (wid,))
        elif hold == "replay":
            paper_revalidation.discover(conn)
            conn.execute("""INSERT INTO paper_engine_revalidation
                         (strategy_id,engine_version,admission_id,status,reason_code,queued_at,updated_at)
                         VALUES (?, ?, 1, 'running','running',datetime('now'),datetime('now'))""",
                         (_SID, BACKTEST_ENGINE_VERSION))
        else:
            conn.execute("UPDATE gauntlet_workflows SET definition_version=definition_version+1 WHERE id=?", (wid,))
    before = _snapshot()
    result = strategy_lifecycle.batch_transition_strategies([_SID], "gauntlet", "Review admission")
    assert not result["ok"] and result["failed"]
    assert _snapshot() == before


@pytest.mark.parametrize("defect", ["missing", "stage", "date", "gone"])
def test_a_forge_selection_cannot_move_a_different_paper_stay(forven_db: object, defect: str) -> None:
    from forven.routers.strategies import BatchTransitionBody, batch_transition_strategies

    _paper()
    original, _ = _snapshot()
    date = original["stage_changed_at"]
    stage = "gauntlet" if defect == "stage" else "paper"
    sid = "absent" if defect == "gone" else _SID
    selected = {} if defect == "missing" else {
        sid: {"stage": stage, "stage_changed_at": "2006-01-01" if defect == "date" else date},
    }
    result = batch_transition_strategies(BatchTransitionBody(ids=[sid], stage="backtesting", selected=selected))
    assert not result["transitioned"] and result["failed"][0]["reason_code"] == "stale_evidence"
    assert _snapshot()[0]["stage"] == "paper"


def test_a_forge_batch_preserves_mixed_results_and_stage_aliases(forven_db: object) -> None:
    from forven.routers.strategies import BatchTransitionBody, batch_transition_strategies

    _paper()
    date = _snapshot()[0]["stage_changed_at"]
    seen = {"stage": "paper_trading", "stage_changed_at": date}
    result = batch_transition_strategies(BatchTransitionBody(
        ids=["absent", _SID], stage="backtesting", selected={"absent": seen, _SID: seen},
    ))
    assert not result["ok"] and result["transitioned"] == [_SID]
    assert result["failed"][0]["id"] == "absent" and len(result["failed"]) == 1
    assert _snapshot()[0]["stage"] == "gauntlet"


@pytest.mark.parametrize("mode", ["same", "older", "unknown", "unavailable", "open"])
def test_forge_does_not_occupy_a_slot_for_a_known_hold(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    from forven.routers.strategies import BatchTransitionBody, batch_transition_strategies

    wid = _paper()
    with get_db() as conn:
        if mode == "older":
            conn.execute("DELETE FROM gauntlet_workflows WHERE id=?", (f"{_SID}-old",))
            conn.execute("UPDATE gauntlet_workflows SET definition_version=definition_version-1 WHERE id=?", (wid,))
        if mode == "unknown":
            conn.execute("UPDATE gauntlet_steps SET status='passed' WHERE workflow_id=? "
                         "AND step_key='validation_optimization'", (wid,))
        if mode == "open":
            conn.execute("""INSERT INTO trades(id,strategy,strategy_id,asset,direction,status,execution_type)
                            VALUES ('held',?,?,'BTC','LONG','OPEN','paper')""", (_SID, _SID))
    before, history = _snapshot()
    calendar = _plan()

    def plan(*args: object, **kwargs: object) -> tasks.ResearchCalendar:
        assert mode != "open"
        if mode == "unavailable":
            raise ValueError("No valid cutoff")
        return calendar

    monkeypatch.setattr(tasks, "selection_calendar", plan)
    body = BatchTransitionBody(
        ids=[_SID], stage="backtesting", require_fresh_window=True,
        selected={_SID: {"stage": "paper", "stage_changed_at": before["stage_changed_at"]}},
    )
    result = batch_transition_strategies(body)
    expected = {"unknown": "prior_research_unverified", "unavailable": "paper_window_unavailable",
                "open": "paper_position_held"}.get(mode, "prior_research_overlap")
    assert not result["transitioned"] and result["failed"][0]["reason_code"] == expected
    after, workflows = _snapshot()
    assert workflows == history
    assert json.loads(after["audit_summary"])[-1]["event"] == "stage_transition_blocked"
    assert all(after[k] == v for k, v in before.items() if k != "audit_summary")
    with get_db() as conn:
        assert not conn.execute("SELECT 1 FROM gate_rejections WHERE strategy_id=?", (_SID,)).fetchone()
    if mode in {"same", "older"}:
        # The last observed bar opens at the previous boundary and lasts 4h.
        # Starting confirmation at that close is allowed, with the history retained.
        calendar = replace(calendar, validation_not_before=calendar.validation_not_before + timedelta(hours=4))
        assert batch_transition_strategies(body)["transitioned"] == [_SID]
        with get_db() as conn:
            active = conn.execute(
                "SELECT * FROM gauntlet_workflows WHERE status='pending' AND strategy_id=?", (_SID,),
            ).fetchall()
        assert len(active) == 1
        assert tasks._prior_window_issue(dict(active[0]), calendar) is None
        assert tasks._prior_window_issue(dict(active[0]), _plan())["reason_code"] == "prior_research_overlap"
