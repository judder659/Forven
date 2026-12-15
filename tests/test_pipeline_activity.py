"""Pipeline counts and queue observations reflect stored work, never guesses."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from unittest.mock import Mock

import pytest

from forven import db
from forven.gauntlet.engine import block_step, claim_next_step
from forven.gauntlet.store import create_or_get_workflow
from forven.pipeline_explain import explain_pipeline, explain_strategy


def _strategy(conn: sqlite3.Connection, sid: str, stage: str, age: int = 1) -> None:
    changed_at = (datetime.now(timezone.utc) - timedelta(days=age)).isoformat()
    conn.execute(
        "INSERT INTO strategies (id, name, stage, status, type, owner, symbol, timeframe, stage_changed_at) "
        "VALUES (?, ?, ?, ?, 'rsi_momentum', 'brain', 'BTC/USDT', '1h', ?)",
        (sid, sid, stage, stage, changed_at),
    )


def _queue(sid: str) -> dict:
    return create_or_get_workflow(strategy_id=sid, settings_snapshot={})


def test_stage_counts_and_probation_filter_do_not_depend_on_card_limit(forven_db: Path) -> None:
    with db.get_db() as conn:
        _strategy(conn, "old", "candidate", age=6)
        _strategy(conn, "g", "testing")
        _strategy(conn, "small", "live")
        _strategy(conn, "full", "live_graduated")
        _strategy(conn, "manual", "prebuilt", age=15)
        _strategy(conn, "reject", "rejected")
        _strategy(conn, "retired", "archived")
        conn.execute("INSERT INTO strategy_probation(strategy_id, state, size_pct) VALUES ('small', 'paused', 25)")
    first = explain_pipeline(limit=1)
    assert [s["id"] for s in first["strategies"]] == ["old"]
    assert first["truncated"] is True
    assert first["counts"] == {
        "total": 4, "shown": 1, "by_status": {"waiting_evidence": 1},
        "by_stage": {"quick_screen": 1, "gauntlet": 1, "live_graduated": 2},
        "by_pipeline_stage": {"quick_screen": 1, "gauntlet": 1, "probation": 1, "live_graduated": 1},
    }
    probation = explain_pipeline(stage="probation")
    assert probation["counts"]["by_pipeline_stage"] == {"probation": 1}
    assert [s["id"] for s in probation["strategies"]] == ["small"]
    assert probation["truncated"] is False


def test_fleet_connections_do_not_grow_per_quick_screen_candidate(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with db.get_db() as conn:
        for i in range(25):
            _strategy(conn, f"s{i}", "quick_screen")
    _queue("s0")
    connect = Mock(wraps=db._connect_db)
    monkeypatch.setattr(db, "_connect_db", connect)
    explain_pipeline(limit=1)
    baseline = connect.call_count
    connect.reset_mock()
    result = explain_pipeline()
    assert len(result["strategies"]) == 25
    assert not result["errors"]
    assert connect.call_count <= baseline + 1


def test_queued_work_is_not_a_missing_backtest_or_a_merit_rejection(forven_db: Path) -> None:
    with db.get_db() as conn:
        _strategy(conn, "first", "quick_screen")
    workflow = _queue("first")
    for report in (explain_strategy("first")["strategy"], explain_pipeline()["strategies"][0]):
        assert report["status"] == "queued"
        assert report["promotable"] is False
        assert report["next_action"]["key"] == "wait"
        assert report["blockers"][0]["step"] == workflow["current_step_key"]
        assert report["blockers"][0]["code"] == "validation_queued"
        assert not any(b["action"]["key"] == "run_backtest" for b in report["blockers"])


def test_current_workflow_and_matching_completion_only(forven_db: Path) -> None:
    from forven.routers.lifecycle import read_pipeline_activity

    with db.get_db() as conn:
        for sid in ("pending", "also", "running", "done", "blocked", "missing"):
            _strategy(conn, sid, "quick_screen")
        _strategy(conn, "past", "archived")
    _queue("pending")
    _queue("also")
    _queue("past")
    blocked = claim_next_step(_queue("blocked")["id"])
    block_step(blocked["id"], "blocked_data", message="Waiting for candles")
    for sid, key in (("running", "old-attempt"), ("done", "current")):
        workflow = _queue(sid)
        step = claim_next_step(workflow["id"])
        with db.get_db() as conn:
            conn.execute(
                "UPDATE gauntlet_steps SET output_json = ? WHERE id = ?",
                (json.dumps({"background_job_id": "current"}), step["id"]),
            )
            conn.execute(
                "INSERT INTO gauntlet_artifacts (workflow_id, step_id, artifact_type, artifact_key, created_at) "
                "VALUES (?, ?, 'background_outcome', ?, datetime('now'))", (workflow["id"], step["id"], key),
            )
    with db.get_db() as conn:
        conn.execute(
            "INSERT INTO gauntlet_workflows (id, strategy_id, definition_version, status, created_at, updated_at) "
            "VALUES ('old-wf', 'running', -1, 'pending', datetime('now'), datetime('now'))"
        )
    summary = read_pipeline_activity()
    assert summary["by_pipeline_stage"] == {"quick_screen": 6}
    assert summary["workflows"] == {"queued": 2, "running": 1, "collecting": 1, "blocked": 1, "unassigned": 1}
    assert summary["largest_wait"] == {
        "stage": "quick_screen", "step": blocked["step_key"], "status": "queued", "count": 2,
    }
    assert summary["workers"]["active"] is None
    assert summary["workers"]["state"] == "missing"
    assert explain_strategy("running")["strategy"]["status"] == "in_flight"
    done = explain_strategy("done")["strategy"]
    assert done["status"] == "collecting"
    assert done["blockers"][0]["code"] == "awaiting_collection"
    assert done["next_action"]["key"] == "wait"


@pytest.mark.parametrize(("age", "active", "expected_state", "expected_count"), [
    (5, 3, "recent", 3), (5, 0, "recent", 0), (5, None, "unavailable", None),
    (1000, 2, "stale", None), (-900, 1, "unavailable", None),
])
def test_worker_sample_must_come_from_a_recent_scheduler_tick(
    forven_db: Path, age: int, active: int | None, expected_state: str, expected_count: int | None,
) -> None:
    from forven.routers.lifecycle import read_pipeline_activity

    checked_at = (datetime.now(timezone.utc) - timedelta(seconds=age)).isoformat()
    db.kv_set("scheduler:gauntlet_workers", {"active": active, "checked_at": checked_at})
    sample = read_pipeline_activity()["workers"]
    assert sample["state"] == expected_state
    assert sample["active"] == expected_count
    assert sample["checked_at"] == checked_at


def test_activity_uses_one_snapshot_if_a_worker_changes_state_between_reads(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import pipeline_activity
    from forven.routers.lifecycle import read_pipeline_activity

    with db.get_db() as conn:
        _strategy(conn, "before", "quick_screen")
    stamp = datetime.now(timezone.utc).isoformat()
    db.kv_set("scheduler:gauntlet_workers", {"active": 0, "checked_at": stamp})
    read_rows = pipeline_activity.active_rows

    def advance_after_count(conn: sqlite3.Connection) -> list[dict]:
        rows = read_rows(conn)
        with db.get_db() as writer:
            writer.execute("UPDATE strategies SET stage='paper', status='paper' WHERE id='before'")
            writer.execute(
                "UPDATE kv SET value = ? WHERE key = 'scheduler:gauntlet_workers'",
                (json.dumps({"active": 1, "checked_at": stamp}),),
            )
        return rows

    monkeypatch.setattr(pipeline_activity, "active_rows", advance_after_count)
    first = read_pipeline_activity()
    assert first["by_pipeline_stage"] == {"quick_screen": 1}
    assert first["workers"]["active"] == 0
    monkeypatch.setattr(pipeline_activity, "active_rows", read_rows)
    second = read_pipeline_activity()
    assert second["by_pipeline_stage"] == {"paper": 1}
    assert second["workers"]["active"] == 1


@pytest.mark.parametrize(("payload", "expected_kind", "expected_status"), [
    ({"transition": {"reason_code": "validation_in_flight"}}, "evidence", "in_flight"),
    ({"reason_code": "artifact_io", "merit": False}, "evidence", "waiting_evidence"),
    ({"reason_code": "gate_contention"}, "contention", "slot_contention"),
    ({"reason_code": "profit_factor_reject", "merit": True}, "merit", "blocked_merit"),
])
def test_failed_workflow_preserves_evidence_classification(
    forven_db: Path, payload: dict, expected_kind: str, expected_status: str,
) -> None:
    with db.get_db() as conn:
        _strategy(conn, "s", "quick_screen")
    step = claim_next_step(_queue("s")["id"])
    block_step(step["id"], "failed_gate", message="Check did not complete", payload=payload)
    report = explain_strategy("s")["strategy"]
    assert report["blockers"][0]["kind"] == expected_kind
    assert report["status"] == expected_status
    assert report["promotable"] is False


def test_brain_and_assistant_count_the_same_active_work(forven_db: Path) -> None:
    from forven import context
    from forven.agents.tools_assistant import _tool_get_pipeline_status

    with db.get_db() as conn:
        for sid, stage in (
            ("S1", "candidate"), ("S2", "live"), ("S3", "archived"),
            ("S4", "backtest_failed"), ("S5", "prebuilt"), ("S6", "rejected"),
        ):
            _strategy(conn, sid, stage)
        conn.execute("INSERT INTO strategy_probation(strategy_id, state, size_pct) VALUES ('S2','paused',25)")
        conn.execute("UPDATE strategies SET metrics='partial' WHERE id='S2'")
        conn.execute(
            "UPDATE strategies SET metrics=?, display_name='Current experiment' WHERE id='S1'",
            (json.dumps({"fitness_score": 0, "sharpe": 1.9}),),
        )
    _queue("S1")
    db.kv_set("scheduler:gauntlet_workers", {
        "active": 12, "checked_at": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
    })

    registry = context._format_strategy_registry()
    assert "[probation] S2" in registry
    assert "[quick_screen] S1 Current experiment | Fitness: 0 | Sharpe: 1.9" in registry
    assert "Fitness: ? | Sharpe: ?" in registry
    assert all(sid not in registry for sid in ("S3", "S4", "S5", "S6"))
    text = context._format_evolution_status()
    assert "quick_screen: 1" in text and "probation: 1" in text
    assert "queued: 1" in text and "Largest wait: 1 queued" in text
    assert "workers: unknown (scheduler sample stale)" in text and "12" not in text
    assistant = json.loads(_tool_get_pipeline_status())
    assert assistant["by_pipeline_stage"] == {"quick_screen": 1, "probation": 1}
    assert assistant["workflows"]["queued"] == 1
    assert assistant["workers"]["state"] == "stale" and assistant["workers"]["active"] is None


def test_brain_registry_reads_recent_details_without_loading_history(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import context
    from forven.pipeline_activity import active_strategy_preview

    with db.get_db() as conn:
        for idx in range(155):
            _strategy(conn, f"active-{idx:03}", "candidate")
            conn.execute("UPDATE strategies SET updated_at=? WHERE id=?", (
                (datetime.now(timezone.utc) - timedelta(hours=idx)).isoformat(), f"active-{idx:03}",
            ))
        _strategy(conn, "archived", "archived")
    connect = Mock(wraps=db._connect_db)
    monkeypatch.setattr(db, "_connect_db", connect)
    total, rows = active_strategy_preview(db.get_db)
    assert connect.call_count == 1
    assert total == 155
    assert [row["id"] for row in rows] == [f"active-{idx:03}" for idx in range(150)]
    assert all("metrics" not in row and "params" not in row for row in rows)
    assert "5 more active strategies" in context._format_strategy_registry()


def test_brain_and_assistant_report_unavailability_without_inventing_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import context, pipeline_activity
    from forven.agents.tools_assistant import _tool_get_pipeline_status

    observed: list[object] = []

    def unavailable(connect: object) -> None:
        observed.append(connect)
        raise sqlite3.OperationalError("Database is locked")

    monkeypatch.setattr(pipeline_activity, "pipeline_activity", unavailable)
    monkeypatch.setattr(pipeline_activity, "active_strategy_preview", unavailable)
    assert "unavailable" in context._format_strategy_registry()
    assert "unavailable" in context._format_evolution_status()
    error = json.loads(_tool_get_pipeline_status())
    assert error["ok"] is False and "Diagnostics" in error["error"]
    assert observed == [db.get_db] * 3
