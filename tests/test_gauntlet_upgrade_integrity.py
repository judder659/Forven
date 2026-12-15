"""Upgrades remeasure old math without displacing newer runs or operator holds."""

from __future__ import annotations

import json

import pytest

from forven import policy
from forven.db import get_db, kv_get
from forven.engine_provenance import BACKTEST_ENGINE_VERSION
from forven.gauntlet import engine, status, store
from tests.test_engine_provenance import _insert_result, _strategy

_OLD = BACKTEST_ENGINE_VERSION - 1


def _candidate(*, status: str = "pending", kind: str = "walk_forward") -> tuple[str, str]:
    sid = _strategy(name=f"Upgrade {kind}")
    wf = store.create_or_get_workflow(
        strategy_id=sid, settings_snapshot={"engine_version": _OLD, "quick_screen": {"min_trades": 7}},
    )
    wid = wf["id"]
    _insert_result(sid, kind, result_id=f"old-{sid}", engine_version=_OLD, created_at="2026-11-10T10:00:00.010Z")
    with get_db() as conn:
        conn.execute("UPDATE gauntlet_workflows SET status=? WHERE id=?", (status, wid))
    return sid, wid


@pytest.mark.parametrize("alias", ["parameter_jitter", "param_jitter"])
def test_freshest_jitter_alias_governs_sweep_gate_and_status(forven_db: object, alias: str) -> None:
    sid, _ = _candidate(kind="param_jitter")
    _insert_result(
        sid, alias, result_id="a-newer", engine_version=BACKTEST_ENGINE_VERSION,
        created_at="2026-11-10T10:00:00.920Z",
    )
    assert policy._check_engine_artifact_freshness(sid, ["parameter_jitter"])[0]
    assert status._latest_robustness_results(sid)["parameter_jitter"]["result_id"] == "a-newer"
    assert engine.requeue_stale_engine_artifacts()["reset"] == 0


def test_current_engine_error_cannot_hide_a_stale_genuine_verdict(forven_db: object) -> None:
    sid, _ = _candidate()
    _insert_result(sid, "walk_forward", status="error", result_id="bad-retry", engine_version=BACKTEST_ENGINE_VERSION)
    ok, reason = policy._check_engine_artifact_freshness(sid, ["walk_forward"])
    assert not ok and getattr(reason, "reason_code", "") == "stale_engine_artifacts"
    assert engine.requeue_stale_engine_artifacts()["reset"] == 1


def test_active_partial_run_requeues_only_its_own_stale_measurements(forven_db: object) -> None:
    sid, wid = _candidate(kind="backtest")
    other, _ = _candidate(kind="backtest")
    with get_db() as conn:
        conn.execute(
            "UPDATE gauntlet_steps SET status='passed', result_id=? WHERE workflow_id=? AND step_key='quick_screen'",
            (f"old-{sid}", wid),
        )
    assert engine.requeue_stale_engine_artifacts()["reset"] == 1
    snapshot = json.loads(store.get_workflow_detail(wid)["workflow"]["settings_snapshot_json"])
    assert snapshot == {"engine_version": BACKTEST_ENGINE_VERSION, "quick_screen": {"min_trades": 7}}
    assert kv_get(engine._engine_rebaseline_marker_key(other)) is None
    assert engine.requeue_stale_engine_artifacts()["reset"] == 0


@pytest.mark.parametrize("held", ["blocked_operator", "blocked_data"])
def test_upgrade_leaves_held_evidence_in_place_without_spending_a_slot(forven_db: object, held: str) -> None:
    sid, wid = _candidate(status=held)
    _, eligible = _candidate(status="passed")
    with get_db() as conn:
        conn.execute(
            "UPDATE gauntlet_steps SET status=?, error_json=? WHERE workflow_id=? AND step_key='quick_screen'",
            (held, json.dumps({"reason_code": "awaiting_data_backfill", "merit": False}), wid),
        )
    original = store.get_workflow_detail(wid)
    assert engine.requeue_stale_engine_artifacts(limit=1)["reset"] == 1
    assert store.get_workflow_detail(wid) == original
    assert kv_get(engine._engine_rebaseline_marker_key(sid)) is None
    assert store.get_workflow_detail(eligible)["workflow"]["status"] == "pending"


def test_unvisited_old_failure_cannot_be_archived_while_upgrade_queue_drains(forven_db: object) -> None:
    first, _ = _candidate(status="passed")
    second, wid = _candidate()
    engine.resume_workflow(wid, runner=lambda *_: {"status": "failed_gate", "message": "old gate failure"})
    assert engine.requeue_stale_engine_artifacts(limit=1)["reset"] == 1
    assert kv_get(engine._engine_rebaseline_marker_key(first))["action"] == "reset"
    assert engine.demote_failed_gate_strategies() == 0
    with get_db() as conn:
        assert conn.execute("SELECT stage FROM strategies WHERE id=?", (second,)).fetchone()[0] == "gauntlet"
    assert engine.requeue_stale_engine_artifacts(limit=1)["reset"] == 1
    assert store.get_workflow_detail(wid)["workflow"]["status"] == "pending"
    # A failure on the replacement engine still counts.
    engine.resume_workflow(wid, runner=lambda *_: {"status": "failed_gate", "message": "fresh failure"})
    assert engine.demote_failed_gate_strategies() == 1


def test_history_in_trash_cannot_reset_a_workflow(forven_db: object) -> None:
    sid, _ = _candidate(status="passed")
    with get_db() as conn:
        conn.execute("INSERT INTO backtest_result_trash VALUES (?, datetime('now'))", (f"old-{sid}",))
    assert engine.requeue_stale_engine_artifacts()["reset"] == 0
    assert policy._check_engine_artifact_freshness(sid, ["walk_forward"])[0]


def test_older_definition_cannot_run_alongside_current_workflow(forven_db: object) -> None:
    sid, old = _candidate()
    with get_db() as conn:
        conn.execute("UPDATE gauntlet_workflows SET definition_version=definition_version-1 WHERE id=?", (old,))
    new = store.create_or_get_workflow(strategy_id=sid)["id"]
    assert engine.list_active_workflow_ids() == [new]
    assert engine.claim_next_step(old) is None
    assert engine.resume_workflow(old, runner=lambda *_: pytest.fail("superseded run"))["steps_run"] == 0


def test_concurrent_backfill_and_manual_creation_share_one_workflow(forven_db: object) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    sid = _strategy()
    rendezvous = Barrier(4, timeout=15)

    def create(actor: str) -> str:
        rendezvous.wait()
        return store.create_or_get_workflow(strategy_id=sid, created_by=actor)["id"]

    with ThreadPoolExecutor(max_workers=4) as pool:
        ids = list(pool.map(create, ("auto_backfill", "api", "agent", "scheduler")))
    assert len(set(ids)) == 1
    assert engine.list_active_workflow_ids() == [ids[0]]
    events = store.get_workflow_detail(ids[0])["events"]
    assert len(events) == 1 and events[0]["event_type"] == "workflow_created"
