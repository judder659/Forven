"""The daily result sweep must preserve both operator data and usable evidence."""
from __future__ import annotations

import errno
import gzip
import json
import os
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from forven import maintenance
from forven import result_artifacts as storage
from forven.config import repo_results_dir
from forven.db import get_db


def test_storage_defaults_and_explicit_disabled_settings() -> None:
    assert storage.storage_settings(None) == {
        "results_artifact_retention_enabled": False,
        "retention_archived_result_artifacts_days": 14,
        "results_artifacts_max_gb": 15,
        "results_min_free_disk_gb": 10,
    }
    assert storage.storage_settings({}, strict=True) == {}
    assert storage.storage_settings({"unrelated": True}, strict=True) == {}
    for key in storage.STORAGE_DEFAULTS:
        for value in (0, 0.0, "0"):
            assert storage.storage_settings({key: value}, strict=True) == {key: 0}
            assert storage.storage_settings({key: value})[key] == 0


@pytest.mark.parametrize("bad", [
    True, False, None, -1, 2.75, "1.5", "nan", "", "Infinity", float("nan"),
    float("inf"), float("-inf"), 10**400, [], {},
])
def test_invalid_storage_setting_cannot_silently_disable_a_guard(bad: object) -> None:
    for key, default in storage.STORAGE_DEFAULTS.items():
        assert storage.storage_settings({key: bad})[key] == default
        with pytest.raises(ValueError, match=key):
            storage.storage_settings({key: bad}, strict=True)


def test_publish_failure_leaves_prior_artifact_intact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tmp_path = tmp_path / "results"
    tmp_path.mkdir()
    filename = "bt_test_chart.json"
    storage.write_artifact(tmp_path, filename, "first")

    def full_disk(_: int) -> None:
        raise OSError(errno.ENOSPC, "disk full")

    monkeypatch.setattr(storage.os, "fsync", full_disk)
    with pytest.raises(OSError, match="disk full"):
        storage.write_artifact(tmp_path, filename, "partial")
    assert list(tmp_path.iterdir()) == [tmp_path / filename]
    assert (tmp_path / filename).read_text() == "first"


@pytest.mark.parametrize(("kind", "prefix"), [
    ("backtest", "bt"), ("optimization", "opt"), ("grid_search", "gs"), ("walk_forward", "wf"),
])
def test_result_and_job_identity_is_shared_with_the_reader(kind: str, prefix: str) -> None:
    from forven import backtest_api

    assert backtest_api._result_artifact_candidate_ids is storage.result_artifact_candidate_ids
    assert storage.result_artifact_candidate_ids("test/id", {"job_id": "a b/c"}, kind) == [
        "test-id", "a-b-c", f"{prefix}_a-b-c",
    ]


@pytest.fixture
def results(forven_db: Path) -> Path:
    path = repo_results_dir()
    path.mkdir(parents=True, exist_ok=True)
    with get_db() as conn:
        conn.executemany(
            "INSERT INTO strategies(id,name,type,status,stage) VALUES(?,?,'custom',?,?)",
            [(stage, stage, stage, stage) for stage in ("archived", "paper", "rejected", "live_graduated")],
        )
    return path


def _record(
    rid: str, *, strategy: str = "archived", kind: str = "backtest",
    job: str | None = None, status: str = "succeeded", metric: str | None = None, trashed: bool = False,
) -> None:
    with get_db() as conn:
        conn.execute(
            """INSERT INTO backtest_results(result_id,strategy_id,result_type,config_json,metrics_json,deleted_at)
               VALUES (?,?,?,?,?,?)""",
            (rid, strategy, kind, json.dumps({"job_id": job, "status": status}),
             json.dumps({"status": metric}), "2020-01-01" if trashed else None),
        )


def _aged(directory: Path, name: str, content: bytes = b"chart") -> Path:
    path = directory / name
    path.write_bytes(content)
    old = time.time() - 20 * 86400
    os.utime(path, (old, old))
    return path


def _recovered(directory: Path) -> dict[str, bytes]:
    found = {}
    for path in (directory / storage.QUARANTINE).glob("*/*"):
        name = path.name.removesuffix(".gz")
        assert name not in found
        found[name] = gzip.decompress(path.read_bytes()) if path.suffix == ".gz" else path.read_bytes()
    return found


def test_only_unambiguous_expired_files_move_and_every_job_alias_is_protected(results: Path) -> None:
    _record("active-result", strategy="paper", job="live ids/a", trashed=True)
    _record("live-graduated", strategy="live_graduated", job="bt_live")
    _record("held", kind="holdout", job="draw/one", trashed=True)
    _record("pending", job="backfill id", kind="optimization", status="polling", trashed=True)
    _record("metric", metric="pending", job="metric id", trashed=True)
    _record("pin", job="pinned/id", trashed=True)
    _record("collision", job="live ids?a")
    _record("task", job="agent id", trashed=True)
    _record("legacy", kind="mystery")
    _record("eligible", strategy="rejected")
    with get_db() as conn:
        conn.execute("UPDATE strategies SET pinned_backtest_id='pin' WHERE id='paper'")
        conn.execute("INSERT INTO backtest_result_trash VALUES ('bt_remote','2020-01-01')")
        conn.execute("INSERT INTO tasks(type,payload,status) VALUES ('test',?,'pending')",
                     (json.dumps({"request": {"job_id": "agent id"}}),))
        conn.execute("INSERT INTO backtest_runs(run_id,strategy_id) VALUES ('bt_link','archived')")
    keep = [
        "active-result_chart.json", "live-ids-a_trades.json", "bt_live-ids-a_chart.json", "bt_live_chart.json",
        "held_chart.json", "draw-one_equity.json", "bt_draw-one_chart.json", "backfill-id_chart.json",
        "opt_backfill-id_chart.json", "metric_chart.json", "bt_metric-id_chart.json", "bt_pinned-id_chart.json",
        "pin_trades_is.json", "pinned-id_benchmark_full.json", "agent-id_chart.json", "bt_agent-id_chart.json",
        "task_trades.json", "bt_link_chart.json", "bt_remote_chart.json", "legacy_chart.json",
        "bt_import_chart.json", "bt_import_trades.json", "random_chart.json", "notes.json",
        "eligible_payload.json", "bt_unknown_payload.json", ".secret_chart.json", "rob_cost_chart.json",
    ]
    for name in keep:
        _aged(results, name)
    _aged(results, "eligible_chart.json")
    assert maintenance.prune_result_artifacts(max_total_gb=1 / storage.GIB) == 1
    assert _recovered(results) == {"eligible_chart.json": b"chart"}
    assert sorted(path.name for path in results.glob("*.json")) == sorted(keep)


def test_pending_trash_and_aliases_survive_while_expired_rows_are_cleaned_atomically(results: Path) -> None:
    from forven.backtest_api import _ResultTrash

    _record("old/rid", job="old job")
    _record("pending", trashed=True, job="task/id")
    _record("hold", kind="holdout", job="holdout", trashed=True)
    _record("running", status="processing", trashed=True)
    _record("incomplete", metric="awaiting_evidence", trashed=True)
    _record("malformed", trashed=True)
    with get_db() as conn:
        conn.execute("UPDATE backtest_results SET metrics_json='broken' WHERE result_id='malformed'")
        conn.execute("INSERT INTO backtest_result_trash VALUES('old/rid','2020-01-01')")
        conn.execute("INSERT INTO tasks(type,payload,status) VALUES ('test',?,'pending')",
                     (json.dumps({"job_id": "task/id"}),))
    eligible = {"old-rid_equity.json", "old-job_trades.json", "bt_old-job_chart.json"}
    for name in eligible | {"bt_task-id_chart.json", "bt_holdout_chart.json", "running_trades.json"}:
        _aged(results, name)
    assert maintenance.prune_trashed_backtest_results(7, batch=1) == 1
    with get_db() as conn:
        assert not conn.execute("SELECT 1 FROM backtest_result_trash").fetchone()
        assert {row[0] for row in conn.execute("SELECT result_id FROM backtest_results")} == {
            "pending", "hold", "running", "incomplete", "malformed",
        }
    assert _ResultTrash.was_removed("old/rid")
    assert _ResultTrash.was_removed("old job")
    assert set(_recovered(results)) == eligible
    assert maintenance.prune_result_artifacts() == 0


def test_new_pin_after_inventory_aborts_the_entire_move(results: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _record("r")
    path = _aged(results, "r_chart.json")
    choose = storage._plan

    def pin_after_selection(*args: object, **kwargs: object) -> list:
        plan = choose(*args, **kwargs)
        assert plan
        with get_db() as writer:
            writer.execute("UPDATE strategies SET pinned_backtest_id='r' WHERE id='archived'")
        return plan

    monkeypatch.setattr(storage, "_plan", pin_after_selection)
    assert maintenance.prune_result_artifacts() == 0
    assert path.read_bytes() == b"chart"
    assert not (results / storage.QUARANTINE).exists()


def test_new_file_cannot_be_moved_with_an_expired_snapshot(results: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _record("r")
    path = _aged(results, "r_chart.json")
    choose = storage._plan

    def replace_after_selection(*args: object, **kwargs: object) -> list:
        plan = choose(*args, **kwargs)
        assert plan
        incoming = results / ".new"
        incoming.write_bytes(b"new result")
        incoming.replace(path)
        return plan

    monkeypatch.setattr(storage, "_plan", replace_after_selection)
    assert maintenance.prune_result_artifacts() == 0
    assert path.read_bytes() == b"new result"


def test_recovery_is_reversible_bounded_and_outside_the_db_lock(
    results: Path, forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = b'{"bars":[1,2,3]}' * 1024
    for i in range(3):
        _record(f"r{i}")
        _aged(results, f"r{i}_chart.json", original)
    compress = storage.compress_recovered

    def assert_writer_available(paths: list[Path]) -> None:
        conn = sqlite3.connect(forven_db, timeout=0)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.rollback()
        finally:
            conn.close()
        compress(paths)

    monkeypatch.setattr(maintenance, "compress_recovered", assert_writer_available)
    assert maintenance.prune_result_artifacts(max_files=2) == 2
    root = results / storage.QUARANTINE
    assert len(list(root.glob("*/*.json.gz"))) == 2
    if os.name == "posix":
        assert root.stat().st_mode & 0o077 == 0
    assert maintenance.prune_result_artifacts(max_files=2) == 1
    assert maintenance.prune_result_artifacts(max_files=2) == 0
    assert _recovered(results) == {f"r{i}_chart.json": original for i in range(3)}


def test_full_disk_preserves_raw_recovery_copy(results: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _record("r")
    original = b"test" * 4096
    _aged(results, "r_chart.json", original)

    def full_disk(_: int) -> None:
        raise OSError(errno.ENOSPC, "disk full")

    monkeypatch.setattr(storage.os, "fsync", full_disk)
    assert maintenance.prune_result_artifacts() == 1
    assert _recovered(results) == {"r_chart.json": original}
    assert len(list((results / storage.QUARANTINE).glob("*/*.json"))) == 1


def test_failed_reference_query_is_not_an_orphan_signal(results: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _aged(results, "bt_native_chart.json")

    def no_db(conn: sqlite3.Connection, keys: set[str]) -> dict:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(storage, "_ownership", no_db)
    assert maintenance.prune_result_artifacts() == 0
    assert path.read_bytes() == b"chart"


def test_closed_or_linked_recovery_folder_never_redirects_result_files(
    results: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    elsewhere = tmp_path / "external"
    elsewhere.mkdir()
    victim = _aged(elsewhere, "bt_victim_chart.json")
    original = _aged(results, "bt_old_chart.json")
    quarantine = results / storage.QUARANTINE
    try:
        quarantine.symlink_to(elsewhere, target_is_directory=True)
    except OSError:
        # Windows without the symlink privilege still supports junctions.
        quarantine.mkdir()
        real = Path.lstat

        def junction(self: Path) -> object:
            info = real(self)
            if self == quarantine:
                return SimpleNamespace(st_mode=info.st_mode, st_file_attributes=storage.stat.FILE_ATTRIBUTE_REPARSE_POINT)
            return info

        monkeypatch.setattr(Path, "lstat", junction)
    assert maintenance.prune_result_artifacts() == 0
    assert victim.read_bytes() == original.read_bytes() == b"chart"
    assert list(elsewhere.iterdir()) == [victim]


def test_low_space_blocks_both_aliases_if_the_second_would_cross_the_limit(
    results: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.backtest_api import _write_backtest_chart_artifacts

    monkeypatch.setattr(maintenance.shutil, "disk_usage", lambda _: SimpleNamespace(free=10 * storage.GIB + 2))
    _write_backtest_chart_artifacts("chart", "bt_chart", {"bars": []})
    assert not list(results.iterdir())


def test_source_and_destination_links_are_protected(results: Path, tmp_path: Path) -> None:
    _record("r")
    outside = _aged(tmp_path, "external")
    alias = results / "r_chart.json"
    os.link(outside, alias)
    assert maintenance.prune_result_artifacts() == 0
    assert alias.exists()
    with pytest.raises(OSError):
        storage.write_artifact(results, alias.name, "overwritten")
    assert outside.read_bytes() == b"chart"


@pytest.mark.parametrize("raw", ["false", "true", 1, 0, None, {}, []])
def test_expiration_consent_does_not_coerce_other_types(raw: object) -> None:
    key = storage.RETENTION_ENABLED
    assert storage.storage_settings({key: raw})[key] is False
    with pytest.raises(ValueError, match=key):
        storage.storage_settings({key: raw}, strict=True)


def test_scheduled_sweep_needs_explicit_consent_even_after_unrelated_settings_saves(results: Path) -> None:
    import asyncio

    from forven import api_core, db, scheduler
    from forven.api_models import PipelineSettingsUpdateBody

    job = {"id": "retention-test", "name": "Maintenance", "command": "",
           "payload": json.dumps({"kind": "db_maintenance"})}
    key = storage.RETENTION_ENABLED
    _record("old")
    _record("trashed", trashed=True)
    path = _aged(results, "old_chart.json")
    trash = _aged(results, "trashed_trades.json")
    previous = {"results_artifacts_max_gb": 15, "retention_archived_result_artifacts_days": 14}
    db.kv_set("forven:pipeline:settings", previous)
    assert api_core.get_pipeline_settings()[key] is False
    assert api_core.get_settings()[key] is False
    assert asyncio.run(scheduler.run_job(job)) == ("ok", None)
    assert path.exists() and trash.exists() and not (results / storage.QUARANTINE).exists()
    with get_db() as conn:
        # The independent trash policy still expires the explicitly trashed DB row.
        assert not conn.execute("SELECT 1 FROM backtest_results WHERE result_id='trashed'").fetchone()
        assert conn.execute("SELECT 1 FROM backtest_results WHERE result_id='old'").fetchone()
    api_core.put_pipeline_settings(PipelineSettingsUpdateBody(updates={"retention_activity_log_days": 90}))
    assert db.kv_get("forven:pipeline:settings")[key] is False
    assert asyncio.run(scheduler.run_job(job)) == ("ok", None)
    assert path.exists() and trash.exists()
    api_core.put_pipeline_settings(PipelineSettingsUpdateBody(updates={key: True}))
    assert api_core.get_settings()[key] is True
    assert asyncio.run(scheduler.run_job(job)) == ("ok", None)
    assert _recovered(results) == {"old_chart.json": b"chart", "trashed_trades.json": b"chart"}
    new = _aged(results, "bt_orphan_chart.json")
    api_core.put_pipeline_settings(PipelineSettingsUpdateBody(updates={key: False}))
    assert asyncio.run(scheduler.run_job(job)) == ("ok", None)
    assert new.exists()


def test_stale_scheduler_snapshot_cannot_move_files_after_opt_out(results: Path) -> None:
    from forven.db import kv_set

    _record("old")
    path = _aged(results, "old_chart.json")
    kv_set("forven:pipeline:settings", {storage.RETENTION_ENABLED: False})
    summary = maintenance.run_db_maintenance({storage.RETENTION_ENABLED: True}, scheduled=True)
    assert summary["result_artifacts_removed"] == 0
    assert path.read_bytes() == b"chart"


def test_archived_gauntlet_references_protect_results_after_workflow_completion(results: Path) -> None:
    from forven.gauntlet.store import init_gauntlet_schema

    _record("previous", job="linked")
    _record("ordinary")
    with get_db() as conn:
        init_gauntlet_schema(conn)
        conn.execute(
            """INSERT INTO gauntlet_workflows(id,strategy_id,definition_version,status,created_at,updated_at)
               VALUES ('old','archived',1,'passed','2020-01-01','2020-01-01')"""
        )
        conn.execute(
            """INSERT INTO gauntlet_artifacts(workflow_id,artifact_type,result_id,created_at)
               VALUES ('old','backtest','previous','2020-01-01')"""
        )
    linked = _aged(results, "bt_linked_chart.json")
    other = _aged(results, "ordinary_chart.json")
    assert maintenance.prune_result_artifacts() == 1
    assert linked.read_bytes() == b"chart"
    assert _recovered(results) == {other.name: b"chart"}


def test_legacy_job_pin_and_retired_owner_collisions_cannot_delete_aliases(results: Path) -> None:
    _record("pinned", job="old pin", trashed=True)
    _record("archive", job="shared job", trashed=True)
    _record("active", strategy="paper", job="shared/job", trashed=True)
    with get_db() as conn:
        conn.execute("UPDATE strategies SET pinned_backtest_id='bt_old-pin' WHERE id='paper'")
    first = _aged(results, "old-pin_chart.json")
    second = _aged(results, "bt_shared-job_chart.json")
    assert maintenance.prune_trashed_backtest_results(7) == 2
    with get_db() as conn:
        assert {row[0] for row in conn.execute("SELECT result_id FROM backtest_results")} == {"pinned"}
    assert maintenance.prune_result_artifacts(max_total_gb=1 / storage.GIB) == 0
    assert first.read_bytes() == second.read_bytes() == b"chart"


def test_no_file_listing_on_an_upgraded_profile_without_work(
    results: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _record("legacy")
    path = _aged(results, "legacy_chart.json")

    def unexpected(_: Path) -> set[str]:
        pytest.fail("An ordinary upgrade must not enumerate result files")

    monkeypatch.setattr(maintenance, "existing_artifact_keys", unexpected)
    summary = maintenance.run_db_maintenance({}, scheduled=True)
    assert summary["result_artifacts_removed"] == 0
    assert path.exists()


def test_later_maintenance_limits_win_over_a_stale_snapshot(results: Path) -> None:
    from forven.db import kv_set

    _record("r")
    path = _aged(results, "r_chart.json")
    kv_set("forven:pipeline:settings", {
        storage.RETENTION_ENABLED: True, "retention_archived_result_artifacts_days": 30,
    })
    assert maintenance.run_db_maintenance({storage.RETENTION_ENABLED: True}, scheduled=True)["result_artifacts_removed"] == 0
    assert path.exists()


def test_result_reader_refuses_an_external_link(results: Path, tmp_path: Path) -> None:
    from forven import backtest_api

    victim = _aged(tmp_path, "private.json", b'{"outside":true}')
    alias = results / "r_chart.json"
    try:
        alias.symlink_to(victim)
    except OSError:
        os.link(victim, alias)
    assert backtest_api._load_result_json_artifact("r", {}, "backtest", "chart") == (None, None)
    assert maintenance.prune_result_artifacts() == 0
    assert alias.exists() and victim.read_bytes() == b'{"outside":true}'


def test_profile_only_packaged_results_use_the_writer_directory(
    forven_db: Path, _isolate_forven_home: Path,
) -> None:
    from forven import backtest_api

    profile = _isolate_forven_home / "data" / "results"
    profile.mkdir(parents=True)
    assert not repo_results_dir().exists()
    assert Path(backtest_api._ensure_result_data_dir()) == profile
    orphan = _aged(profile, "bt_package_chart.json")
    assert maintenance.prune_result_artifacts() == 1
    assert _recovered(profile) == {orphan.name: b"chart"}


def test_unrelated_db_write_does_not_starve_quarantine(
    results: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _record("r")
    path = _aged(results, "r_chart.json")
    choose = storage._plan

    def log_activity_after_selection(*args: object, **kwargs: object) -> list:
        plan = choose(*args, **kwargs)
        assert plan
        with get_db() as writer:
            writer.execute(
                "INSERT INTO activity_log(level, source, message, created_at) "
                "VALUES ('info', 'test', 'heartbeat', datetime('now'))"
            )
        return plan

    monkeypatch.setattr(storage, "_plan", log_activity_after_selection)
    assert maintenance.prune_result_artifacts() == 1
    assert not path.exists()
    assert _recovered(results) == {"r_chart.json": b"chart"}
