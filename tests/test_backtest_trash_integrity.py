"""Public result-trash workflows on a disposable database, including one-shot audit retention."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi import HTTPException

from forven import api_core as core
from forven import db
from forven.maintenance import prune_trashed_backtest_results
from forven.robustness import engine
from tests.test_research_holdout import CUTOFF, _insert_holdout, _insert_strategy
from tests.test_research_holdout import holdout_on as holdout_on

pytestmark = pytest.mark.usefixtures("forven_db", "holdout_on")


def _insert(rid: str, *, status: str = "succeeded", pinned: bool = False) -> None:
    sid = "S-" + rid
    _insert_strategy(sid)
    with db.get_db() as conn:
        metrics = {"scored_window": "whole", "total_return_pct": 0.15, "sharpe": 1.3, "total_trades": 8}
        cfg = {"job_id": "job-" + rid, "status": status, "strategy_name": "Test " + rid}
        conn.execute(
            """INSERT INTO backtest_results
               (result_id,strategy_id,result_type,symbol,timeframe,created_at,metrics_json,config_json)
               VALUES (?,?,'backtest','ETH/USDT','4h','2026-01-04T12:30:00Z',?,?)""",
            (rid, sid, json.dumps(metrics), json.dumps(cfg)),
        )
        if pinned:
            conn.execute("UPDATE strategies SET pinned_backtest_id=? WHERE id=?", (rid, sid))


def _assert_status(code: int, function: object, rid: str) -> None:
    with pytest.raises(HTTPException) as exc:
        function(rid)
    assert exc.value.status_code == code


def test_sqlite_trash_round_trip_uses_effective_retention_and_percentage_points(monkeypatch: pytest.MonkeyPatch) -> None:
    def legacy_source() -> list:
        pytest.fail("Trash should read SQLite in one batch.")

    monkeypatch.setattr(core, "_chroma_backtest_records", legacy_source)
    db.kv_set("forven:pipeline:settings", {"retention_backtest_trash_days": 8})
    for rid in ("old", "new"):
        _insert(rid)
        assert core.trash_backtest_result(rid) == {"status": "ok", "id": rid}
    with db.get_db() as conn:
        conn.execute("UPDATE backtest_result_trash SET deleted_at='2020-01-01' WHERE result_id='old'")
    latest = core.get_backtest_trash(limit=1)
    assert len(latest) == 1
    assert latest[0] == {
        "id": "new", "job_id": "job-new", "strategy_name": "Test new", "strategy_id": "S-new",
        "symbol": "ETH/USDT", "timeframe": "4h", "result_type": "backtest",
        "created_at": "2026-01-04T12:30:00Z", "deleted_at": latest[0]["deleted_at"],
        "days_until_purge": 8, "total_return": 15.0, "annualized_return_pct": None,
        "sharpe_ratio": 1.3, "protected_reason": None, "retains_holdout_draw": False,
    }
    assert core.get_backtest_trash()[1]["days_until_purge"] == 0
    json.dumps(latest, allow_nan=False)
    db.kv_set("forven:pipeline:settings", {"retention_backtest_trash_days": 0})
    assert core.get_backtest_trash()[0]["days_until_purge"] is None
    core.recover_backtest_result("new")
    assert [r["id"] for r in core.get_backtest_trash()] == ["old"]
    with db.get_db() as conn:
        assert conn.execute("SELECT deleted_at FROM backtest_results WHERE result_id='new'").fetchone()[0] is None


def test_permanent_delete_requires_tombstone_and_cannot_resurrect_independent_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _insert("first")
    _insert("second")
    monkeypatch.setattr(core, "_result_data_dirs", lambda: [str(tmp_path)])
    artifacts = [tmp_path / f"{rid}_trades.json" for rid in ("first", "job-first")]
    for path in artifacts:
        path.write_text('[{"return_pct":0.22}]')
    _assert_status(404, core.permanent_delete_backtest_result, "first")
    core.trash_backtest_result("first")
    assert core.permanent_delete_backtest_result("first") == {"status": "ok", "id": "first"}
    assert core.get_backtest_trash() == []
    for alias in ("first", "job-first"):
        _assert_status(404, lambda rid: core.get_backtest_result(rid, remote_skip=True), alias)
    _assert_status(404, core.recover_backtest_result, "first")
    assert [p.read_text() for p in artifacts] == ['[{"return_pct":0.22}]'] * 2
    with db.get_db() as conn:
        assert [r[0] for r in conn.execute("SELECT result_id FROM backtest_results")] == ["second"]
        assert not conn.execute("SELECT 1 FROM backtest_result_trash").fetchone()


@pytest.mark.parametrize("mode", ["single", "empty"])
def test_protected_rows_survive_purge_and_can_be_restored(mode: str) -> None:
    _insert("pinned", pinned=True)
    _insert("active", status="running")
    _insert("done")
    _assert_status(409, core.trash_backtest_result, "active")
    with db.get_db() as conn:
        core._set_backtest_result_trash(conn, "active")  # Existing tombstone from an older install.
    assert core.batch_delete_results({"ids": ["pinned", "done"]})["count"] == 2
    before = {row["id"]: row for row in core.get_backtest_trash()}
    for rid in ("pinned", "active"):
        assert before[rid]["protected_reason"]
        assert before[rid]["days_until_purge"] is None
    if mode == "single":
        for rid in ("pinned", "active"):
            _assert_status(409, core.permanent_delete_backtest_result, rid)
        core.permanent_delete_backtest_result("done")
    else:
        answer = core.empty_backtest_trash()
        assert answer["count"] == 1 and answer["protected"] == 2
    assert {row["id"] for row in core.get_backtest_trash()} == {"pinned", "active"}
    assert core.batch_recover_results({"ids": ["pinned", "active"]})["count"] == 2
    assert not core.get_backtest_trash()


@pytest.mark.parametrize("mode", ["single", "empty"])
def test_purged_holdout_loses_the_payload_but_never_grants_another_draw(mode: str) -> None:
    _insert_holdout("S-H", status="succeeded", verdict="PASS", rid="held")
    core.batch_delete_results({"ids": ["held"]})
    summary = core.get_backtest_trash()[0]
    assert summary["retains_holdout_draw"] and summary["days_until_purge"] is None
    assert not summary["protected_reason"] and summary["total_return"] is None
    assert engine.holdout_state("S-H")["state"] == "review"
    assert core.batch_recover_results({"ids": ["held"]})["count"] == 1
    assert engine.holdout_state("S-H")["state"] == "pass"
    core.trash_backtest_result("held")
    if mode == "single":
        core.permanent_delete_backtest_result("held")
    else:
        assert core.empty_backtest_trash()["count"] == 1
    assert not core.get_backtest_trash()
    assert engine.ensure_holdout("S-H")["state"] == "review"
    assert engine.holdout_family_shots("donchian", CUTOFF) == 1
    _assert_status(404, core.recover_backtest_result, "held")
    _assert_status(404, lambda rid: core.get_backtest_result(rid, remote_skip=True), "held")
    with db.get_db() as conn:
        row = conn.execute("SELECT config_json, metrics_json FROM backtest_results WHERE result_id='held'").fetchone()
        assert json.loads(row["metrics_json"]) == {}
        assert "verdict" not in row["config_json"] and "PASS" not in row["config_json"]


def test_batch_restore_and_delete_are_atomic_when_one_request_is_invalid() -> None:
    _insert("good")
    _insert("busy", status="running")
    with pytest.raises(HTTPException):
        core.batch_delete_results({"ids": ["good", "busy"]})
    assert core.get_backtest_trash() == []
    core.trash_backtest_result("good")
    with pytest.raises(HTTPException):
        core.batch_recover_results({"ids": ["good", "never-deleted"]})
    assert [row["id"] for row in core.get_backtest_trash()] == ["good"]


def test_local_retention_preserves_pending_legacy_jobs_and_tombstones_without_a_local_row() -> None:
    _insert("busy", status="running")
    with db.get_db() as conn:
        conn.executemany(
            "INSERT INTO backtest_result_trash VALUES (?, '2020-01-01')",
            [("busy",), ("remote",)],
        )
    assert prune_trashed_backtest_results(7) == 0
    assert {row["id"] for row in core.get_backtest_trash()} == {"busy", "remote"}
    _assert_status(409, core.permanent_delete_backtest_result, "remote")
    core.recover_backtest_result("remote")
    assert [row["id"] for row in core.get_backtest_trash()] == ["busy"]


def test_result_trash_and_recovery_are_reachable_via_the_existing_public_routes() -> None:
    from fastapi.testclient import TestClient

    from forven.api import app

    _insert("api-result")
    client = TestClient(app)
    assert client.delete("/api/results/api-result/permanent").status_code == 404
    assert client.delete("/api/results/api-result").status_code == 200
    payload = client.get("/api/results/trash?limit=5")
    assert payload.status_code == 200 and payload.json() == core.get_backtest_trash()
    assert payload.json()[0]["id"] == "api-result"
    assert client.post("/api/results/api-result/recover").status_code == 200
    assert client.get("/api/results/trash").json() == []
    assert client.post("/api/results/batch-delete", json={"ids": ["api-result"]}).json()["count"] == 1
    assert client.post("/api/results/batch-recover", json={"ids": ["api-result"]}).json()["count"] == 1
    assert client.delete("/api/results/api-result").status_code == 200
    assert client.delete("/api/results/api-result/permanent").status_code == 200
    assert client.post("/api/results/api-result/recover").status_code == 404
    assert client.get("/api/results/trash").json() == []


def test_large_purge_processes_every_eligible_tombstone_while_leaving_a_pin() -> None:
    _insert("pinned", pinned=True)
    core.trash_backtest_result("pinned")
    with db.get_db() as conn:
        conn.executemany(
            "INSERT INTO backtest_results(result_id, strategy_id, result_type, deleted_at) "
            "VALUES (?, 'S-pinned', 'backtest', '2026-01-01')", [(f"expired-{idx}",) for idx in range(521)],
        )
        conn.execute(
            "INSERT INTO backtest_result_trash(result_id, deleted_at) SELECT result_id, deleted_at "
            "FROM backtest_results WHERE result_id LIKE 'expired-%'"
        )
    assert core.empty_backtest_trash() == {"status": "ok", "count": 521, "protected": 1}
    assert [row["id"] for row in core.get_backtest_trash()] == ["pinned"]
    with db.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM backtest_results").fetchone()[0] == 1


@pytest.mark.parametrize("recover", [True, False])
def test_tombstone_and_row_remain_consistent_when_a_write_fails(recover: bool) -> None:
    _insert("original")
    if recover:
        core.trash_backtest_result("original")
    with db.get_db() as conn:
        conn.execute(
            """CREATE TRIGGER refuse_trash_change BEFORE UPDATE OF deleted_at ON backtest_results
               BEGIN SELECT RAISE(ABORT, 'disposable write failure'); END"""
        )
    _assert_status(409, core.recover_backtest_result if recover else core.trash_backtest_result, "original")
    with db.get_db() as conn:
        assert bool(conn.execute("SELECT 1 FROM backtest_result_trash").fetchone()) == recover
        assert bool(conn.execute("SELECT deleted_at FROM backtest_results").fetchone()[0]) == recover
