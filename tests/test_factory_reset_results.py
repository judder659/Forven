"""A confirmed reset can retire this profile's result files, never an entire mount."""
from __future__ import annotations

import os
import sqlite3
import stat
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Iterator

import pytest

from forven import config, db
from forven.result_artifacts import QUARANTINE

KEEP = [key for key in db.FACTORY_RESET_CATEGORIES if key != "pipeline_data"]


@pytest.fixture
def external(forven_db: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    assert config.FORVEN_HOME.is_relative_to(tmp_path) and db.FORVEN_DB.is_relative_to(tmp_path)
    root = tmp_path / "mapped drive" / "custom reports"
    root.mkdir(parents=True)
    monkeypatch.setenv("FORVEN_REPO_RESULTS_DIR", str(root))
    with db.get_db() as conn:
        conn.execute("INSERT INTO strategies(id, name) VALUES('S00042','Fixture')")
        conn.execute(
            """INSERT INTO backtest_results(result_id, strategy_id, config_json)
               VALUES('bt_run123','S00042','{"job_id":"run123"}')"""
        )
    return root


def put(path: Path, data: bytes = b"[]") -> Path:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_only_catalogued_artifacts_move_to_new_recovery_storage(external: Path) -> None:
    internal = config.FORVEN_HOME / "data" / "results"
    files = [
        put(external / "bt_run123_trades.json", b"[1]"),
        put(external / "run123_equity_full.json", b"[2]"),
        put(internal / "bt_run123_chart.json", b"{}"),
        put(internal / "S42_trades.json", b"[3]"),
    ]
    previous = external / QUARANTINE
    previous.mkdir(mode=0o700)
    preserved = [
        put(previous / "saved-before" / "bt_run123_trades.json", b"recovered"),
        put(external / "do-not-touch" / "bt_run123_trades.json"),
        put(external / "other_trades.json"),
        put(external / "S42_trades.json"),
        put(external / "bt_run123.json"),
        put(external / "bt_run123_trades.json.gz"),
        put(external / ".result-pending"),
        put(external / "photos.bin"),
        put(internal / "notes.md"),
    ]
    original = {f: f.read_bytes() for f in files + preserved}
    result = db.factory_reset(KEEP)
    assert result["status"] == "ok" and result["wiped"] == ["pipeline_data"]
    with db.get_db() as conn:
        assert not conn.execute("SELECT * FROM backtest_results").fetchone()
    for path in preserved:
        assert path.read_bytes() == original[path]
    for path in files:
        assert not path.exists()
        copies = list((path.parent / QUARANTINE).glob(f"saved-*/{path.name}"))
        assert any(copy.read_bytes() == original[path] for copy in copies)


def test_confirmed_reset_handles_a_new_ledger_ahead_of_the_wall_clock(
    external: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import result_artifacts

    local = put(config.FORVEN_HOME / "data" / "results" / "S2_trades.json", b"local")
    shared = put(external / local.name, b"shared")
    # The filesystem can timestamp a just-closed file ahead of time.time().
    now = local.stat().st_mtime - 0.01
    monkeypatch.setattr(result_artifacts, "time", SimpleNamespace(time=lambda: now))
    assert not result_artifacts._inventory(local.parent, minimum_age=0)[0]
    assert not result_artifacts._inventory(local.parent, minimum_age=86400)[0]
    db.factory_reset(KEEP)
    assert shared.read_bytes() == b"shared"
    assert not local.exists()
    recovered, = (local.parent / QUARANTINE).glob("saved-*/S2_trades.json")
    assert recovered.read_bytes() == b"local"


def test_reset_keeps_every_file_when_pipeline_data_is_kept(external: Path) -> None:
    owned = put(external / "bt_run123_trades.json")
    db.factory_reset([key for key in db.FACTORY_RESET_CATEGORIES if key != "activity_log"])
    assert owned.read_bytes() == b"[]"
    assert not (external / QUARANTINE).exists()


@pytest.mark.parametrize("link_position", ["root", "parent", "quarantine"])
def test_junction_or_reparse_point_never_redirects_a_reset(
    external: Path, monkeypatch: pytest.MonkeyPatch, link_position: str,
) -> None:
    path = put(external / "bt_run123_trades.json")
    recovery_root = external / QUARANTINE
    recovery_root.mkdir(mode=0o700)
    recovered = put(recovery_root / "existing" / "bt_run123_trades.json")
    link = {"root": external, "parent": external.parent, "quarantine": recovery_root}[link_position]
    lstat = Path.lstat

    def junction(self: Path) -> object:
        info = lstat(self)
        if self == link:
            return SimpleNamespace(st_mode=info.st_mode, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        return info

    monkeypatch.setattr(Path, "lstat", junction)
    db.factory_reset(KEEP)
    assert path.read_bytes() == b"[]" and recovered.read_bytes() == b"[]"
    assert sorted(p.name for p in recovery_root.iterdir()) == ["existing"]


def test_no_reset_through_linked_or_explicit_recovery_root(
    external: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    target = put(external / "bt_run123_trades.json")
    alias = tmp_path / "alias"
    try:
        alias.symlink_to(external.parent, target_is_directory=True)
        root = alias / external.name
    except OSError:
        # Also exercise an explicit unsafe path on hosts with no symlink privilege.
        root = external / ".." / external.name
    monkeypatch.setenv("FORVEN_REPO_RESULTS_DIR", str(root))
    backup = put(config.FORVEN_HOME / "data" / QUARANTINE / "saved-1" / "bt_run123_trades.json")
    db.factory_reset(KEEP)
    assert target.read_bytes() == b"[]"
    with db.get_db() as conn:
        conn.execute("INSERT INTO strategies(id, name) VALUES('S00042', 'Fixture')")
        conn.execute("INSERT INTO backtest_results(result_id, strategy_id) VALUES('bt_run123','S00042')")
    monkeypatch.setenv("FORVEN_REPO_RESULTS_DIR", str(backup.parent))
    db.factory_reset(KEEP)
    assert backup.read_bytes() == b"[]"


def test_hard_links_and_symlink_artifacts_stay_untouched(external: Path, tmp_path: Path) -> None:
    original = put(tmp_path / "outside.json", b"private")
    hard = external / "bt_run123_trades.json"
    symbolic = external / "bt_run123_equity.json"
    os.link(original, hard)
    try:
        symbolic.symlink_to(original)
    except OSError:
        os.link(original, symbolic)
    db.factory_reset(KEEP)
    assert hard.samefile(original) and symbolic.samefile(original)
    assert original.read_bytes() == b"private"


def test_rollback_never_leaves_saved_runs_without_files(external: Path) -> None:
    path = put(external / "bt_run123_trades.json", b"[4]")
    with db.get_db() as conn:
        conn.execute("""CREATE TRIGGER abort_reset BEFORE INSERT ON container_counters
                        BEGIN SELECT RAISE(ABORT,'counter write failed'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="counter write failed"):
        db.factory_reset(KEEP)
    with db.get_db() as conn:
        assert conn.execute("SELECT result_id FROM backtest_results").fetchone()[0] == "bt_run123"
    assert path.read_bytes() == b"[4]"
    assert not (external / QUARANTINE).exists()


def test_commit_time_replacement_is_not_the_reviewed_artifact(
    external: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = put(external / "bt_run123_trades.json", b"[5]")
    get_db_immediate = db.get_db_immediate
    replaced = False

    @contextmanager
    def replace_after_commit() -> Iterator[sqlite3.Connection]:
        nonlocal replaced
        with get_db_immediate() as conn:
            yield conn
        if not replaced:
            replaced = True
            put(external / "changed.tmp", b"other process").replace(path)

    monkeypatch.setattr(db, "get_db_immediate", replace_after_commit)
    db.factory_reset(KEEP)
    assert replaced
    assert path.read_bytes() == b"other process"
