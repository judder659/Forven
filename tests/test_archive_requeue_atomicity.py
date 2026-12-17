"""Archive recovery must commit exactly one fresh workflow and the matching stage."""
from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import pytest

from forven import brain, evolution
from forven.db import get_db
from forven.gauntlet import store, tasks
from tests.test_gate_plan_requeue import _archive_with_failed_workflow
from tests.test_gauntlet_research_calendar import _plan

_SID = "S-REQUEUE"


def _archive(*, sid: str = _SID, no_workflow: bool = False) -> str:
    wid = _archive_with_failed_workflow(sid)
    calendar = _plan()
    with get_db() as conn:
        conn.execute("""UPDATE strategies SET metrics='{"total_trades":35}', verdict='FAIL' WHERE id=?""", (sid,))
        if no_workflow:
            conn.execute("DELETE FROM gauntlet_workflows WHERE strategy_id=?", (sid,))
            return wid
        conn.execute("UPDATE gauntlet_steps SET status='pending', output_json='{}' WHERE workflow_id=?", (wid,))
        conn.execute(
            """UPDATE gauntlet_steps SET status='passed', output_json=?
               WHERE step_key='quick_screen' AND workflow_id=?""",
            (json.dumps({"research_calendar": calendar.as_dict()}), wid),
        )
        conn.execute(
            """INSERT INTO backtest_results
               (result_id,strategy_id,result_type,timeframe,end_date,config_json,metrics_json)
               VALUES (?,?,'backtest','4h',?,'{"status":"succeeded"}','{"verdict":"FAIL"}')""",
            (f"proof-{sid}", sid, calendar.validation_not_before.isoformat()),
        )
        conn.execute(
            """UPDATE gauntlet_steps SET status='passed', result_id=?
               WHERE step_key='confirmation_backtest' AND workflow_id=?""", (f"proof-{sid}", wid),
        )
        conn.execute(
            """UPDATE gauntlet_steps SET status='failed_gate' WHERE step_key='paper_promotion_gate' AND workflow_id=?""",
            (wid,),
        )
    return wid


def _snapshot(sid: str = _SID) -> tuple[dict, list[dict]]:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM strategies WHERE id=?", (sid,)).fetchone()
        ids = conn.execute("SELECT id FROM gauntlet_workflows WHERE strategy_id=? ORDER BY id", (sid,)).fetchall()
    return dict(row), [store.get_workflow_detail(wid) for (wid,) in ids]


def _insert_hold(kind: str, wid: str) -> None:
    with get_db() as conn:
        if kind in {"pending", "pending_approval", "running"}:
            conn.execute(
                """INSERT INTO approvals(approval_type,target_id,status,created_at,updated_at)
                   VALUES ('promotion',?,?,datetime('now'),datetime('now'))""", (_SID, kind),
            )
        elif kind in {"live", "paper", "legacy_position"}:
            conn.execute(
                """INSERT INTO trades(id,strategy,strategy_id,asset,direction,status,execution_type)
                   VALUES ('position',?,?,'BTC','LONG','OPEN',?)""",
                (_SID, None if kind == "legacy_position" else _SID, "live" if kind == "live" else "paper"),
            )
        elif kind == "worker":
            conn.execute("UPDATE gauntlet_steps SET status='running' WHERE workflow_id=? AND step_key='walk_forward'", (wid,))
        elif kind == "operator":
            conn.execute("UPDATE gauntlet_steps SET status='blocked_operator' WHERE workflow_id=? AND step_key='walk_forward'", (wid,))
        elif kind == "task":
            conn.execute("INSERT INTO agent_tasks(strategy_id,type,status) VALUES (?,'optimization','running')", (_SID,))
        elif kind == "backtest":
            conn.execute(
                """INSERT INTO backtest_results(result_id,strategy_id,result_type,config_json,metrics_json)
                   VALUES ('job',?,'backtest','{"status":"pending"}','{}')""", (_SID,),
            )
        elif kind == "replay":
            from forven.paper_revalidation import _SCHEMA

            conn.execute(_SCHEMA)
            conn.execute(
                """INSERT INTO paper_engine_revalidation
                   (strategy_id,engine_version,admission_id,status,reason_code,queued_at,updated_at)
                   VALUES (?,14,1,'running','running',datetime('now'),datetime('now'))""", (_SID,),
            )
        elif kind == "probation":
            conn.execute("INSERT INTO strategy_probation(strategy_id,state,size_pct) VALUES (?,'active',25)", (_SID,))
        elif kind == "incomplete":
            conn.execute("DELETE FROM gauntlet_steps WHERE workflow_id=? AND step_key='quick_screen'", (wid,))
        elif kind == "superseded":
            conn.execute("UPDATE gauntlet_workflows SET definition_version=definition_version+1 WHERE id=?", (wid,))
        elif kind == "manual":
            conn.execute("UPDATE strategies SET status='manual' WHERE id=?", (_SID,))
        else:
            raise AssertionError(kind)


@pytest.mark.parametrize("kind", [
    "pending", "pending_approval", "running", "worker", "operator", "task", "backtest", "probation", "replay",
    "paper", "live", "legacy_position", "superseded", "incomplete", "manual",
])
def test_operator_requeue_retains_stage_and_evidence_on_a_hold(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    monkeypatch.setattr(brain, "_alert_stage_change_blocked_by_open_live", lambda *_: None)
    wid = _archive()
    _insert_hold(kind, wid)
    before = _snapshot()
    [result] = evolution.paper_requeue([_SID], actor="api")
    assert "workflow_id" not in result
    assert result.get("error") or result.get("detail")
    after = _snapshot()
    if kind == "live":
        # The live safety guard continues to audit the refused transition.
        audit = json.loads(after[0].pop("audit_summary"))
        assert audit[-1]["event"] == "stage_transition_blocked"
        assert audit[-1]["from"] == audit[-1]["to"] == "archived"
        before[0].pop("audit_summary")
    assert after == before


@pytest.mark.parametrize("race", ["pending", "worker", "paper", "params"])
def test_intervening_work_or_operator_edit_wins_before_commit(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, race: str,
) -> None:
    wid = _archive()
    after_change = []

    def intervening_change(*_: Any) -> tuple[bool, str]:
        if race == "params":
            with get_db() as conn:
                conn.execute("""UPDATE strategies SET params='{"rsi_period":99}' WHERE id=?""", (_SID,))
        else:
            _insert_hold(race, wid)
        after_change.append(_snapshot())
        return True, "okay"

    monkeypatch.setattr(brain, "verify_backtest_exists_for_stage_transition", intervening_change)
    [result] = evolution.paper_requeue([_SID])
    assert "workflow_id" not in result and result.get("error")
    assert after_change == [_snapshot()]


@pytest.mark.parametrize("operation,table,no_workflow", [
    ("INSERT", "gauntlet_events", False), ("UPDATE", "gauntlet_steps", False),
    ("UPDATE", "strategies", False), ("INSERT", "strategy_events", False),
    ("INSERT", "gauntlet_steps", True), ("UPDATE", "strategies", True),
])
def test_write_failure_rolls_back_all_changes_and_same_request_can_retry(
    forven_db: object, operation: str, table: str, no_workflow: bool,
) -> None:
    _archive(no_workflow=no_workflow)
    before = _snapshot()
    with get_db() as conn:
        conn.execute(f"""CREATE TRIGGER stop_requeue BEFORE {operation} ON {table}
                         BEGIN SELECT RAISE(ABORT,'requeue interrupted'); END""")
    [failed] = evolution.paper_requeue([_SID])
    assert "requeue interrupted" in failed["error"]
    assert _snapshot() == before
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM strategy_events WHERE strategy_id=?", (_SID,)).fetchone()[0] == 0
        conn.execute("DROP TRIGGER stop_requeue")
    [success] = evolution.paper_requeue([_SID])
    assert success["stage"] == "quick_screen" and success["workflow_id"]
    row, _ = _snapshot()
    assert json.loads(row["metrics"]) == {evolution.REQUEUE_STALE_METRICS_KEY: row["stage_changed_at"]}


@pytest.mark.parametrize("mode", ["operator", "restore", "new_definition"])
def test_archive_recheck_retains_failed_confirmation_dates(forven_db: object, mode: str) -> None:
    wid = _archive()
    if mode == "new_definition":
        with get_db() as conn:
            conn.execute("DELETE FROM gauntlet_workflows WHERE id=?", (f"{_SID}-old",))
            conn.execute("UPDATE gauntlet_workflows SET definition_version=definition_version-1 WHERE id=?", (wid,))
    if mode == "restore":
        assert brain.transition_stage(_SID, "quick_screen", actor="ui")["to"] == "quick_screen"
        restarted = wid
    else:
        [result] = evolution.paper_requeue([_SID])
        restarted = result["workflow_id"]
        assert (wid != restarted) == (mode == "new_definition")
    with get_db() as conn:
        events = conn.execute(
            """SELECT payload_json FROM gauntlet_events
               WHERE workflow_id=? AND event_type='workflow_reset'""", (wid,),
        ).fetchall()
        assert len(events) == 1
        expected = _plan().validation_not_before + timedelta(hours=4)
        assert json.loads(events[0][0])["prior_observed_close"] == expected.isoformat()
        assert conn.execute("SELECT COUNT(*) FROM backtest_results").fetchone()[0] == 1
    workflow = store.get_workflow_detail(restarted)["workflow"]
    assert tasks._prior_window_issue(workflow, _plan())["reason_code"] == "prior_research_overlap"


def test_requeue_rejects_invalid_or_overriding_requests(forven_db: object) -> None:
    _archive()
    before = _snapshot()
    request = brain._ArchiveRequeue(_SID, "archived", before[0]["stage_changed_at"])
    for kwargs in [{"_archive_requeue": {}}, {"_archive_requeue": request, "force": True},
                   {"_archive_requeue": request, "skip_approval_gate": True}]:
        with pytest.raises(ValueError, match="operator request"):
            brain.transition_stage(_SID, "quick_screen", actor="api", **kwargs)
    assert _snapshot() == before


def test_missing_current_settings_cannot_fall_back_to_an_ordinary_restore(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _archive()
    before = _snapshot()
    monkeypatch.setattr("forven.gauntlet.settings.build_settings_snapshot", lambda: None)
    [result] = evolution.paper_requeue([_SID])
    assert "settings" in result["error"]
    assert _snapshot() == before


def test_concurrent_reentry_cannot_be_reported_as_our_requeue(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _archive()
    changed = []

    def intervene(*_: Any) -> tuple[bool, str]:
        with get_db() as conn:
            conn.execute("""UPDATE strategies SET stage='quick_screen',status='quick_screen',
                            stage_changed_at='2026-04-01' WHERE id=?""", (_SID,))
        changed.append(_snapshot())
        return True, "okay"

    monkeypatch.setattr(brain, "verify_backtest_exists_for_stage_transition", intervene)
    [result] = evolution.paper_requeue([_SID])
    assert "workflow_id" not in result and result["detail"] == "re-queue was blocked"
    assert changed == [_snapshot()]


def test_each_archive_has_its_own_transaction(forven_db: object) -> None:
    held = _archive()
    ready = _archive(sid="S-READY")
    _insert_hold("pending", held)
    before = _snapshot()
    failed, succeeded = evolution.paper_requeue([_SID, "S-READY"], actor="api")
    assert failed.get("error") and "workflow_id" not in failed
    assert succeeded["workflow_id"] == ready
    assert _snapshot() == before


def test_ordinary_restore_does_not_commit_a_partial_reset(forven_db: object) -> None:
    import sqlite3

    wid = _archive()
    before = _snapshot()
    with get_db() as conn:
        conn.execute("""CREATE TRIGGER stop_restore BEFORE UPDATE ON gauntlet_workflows
                        WHEN NEW.status='pending' BEGIN SELECT RAISE(ABORT,'interrupted reset'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="interrupted reset"):
        brain.transition_stage(_SID, "quick_screen", actor="ui")
    assert _snapshot() == before
    assert store.get_workflow_detail(wid)["workflow"]["status"] == "failed_gate"
