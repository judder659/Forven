"""Full-profile tests for the explicit offline Gauntlet recovery utility."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from forven.db import get_db
from tests.test_gauntlet_detached_recovery import _claimed

_COMMAND = Path(__file__).resolve().parents[1] / "scripts" / "repair_detached_gauntlet.py"
_CHILDREN = ("gauntlet_steps", "gauntlet_artifacts", "gauntlet_events")


def _run(*args: object, ok: bool = True) -> dict:
    process = subprocess.run(
        [sys.executable, "-I", str(_COMMAND), *map(str, args)],
        text=True, capture_output=True, timeout=30, check=False,
    )
    assert process.returncode == (0 if ok else 2), (process.stdout, process.stderr)
    result = json.loads(process.stdout)
    assert result["ok"] is ok
    assert "synthetic-private-value" not in process.stdout + process.stderr
    return result


def _hash(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


@pytest.fixture
def snapshot(forven_db: Path, tmp_path: Path) -> Path:
    _claimed("S-OPERATING")
    detached, step = _claimed("S-HISTORY")
    path = tmp_path / "offline" / "snapshot.db"
    path.parent.mkdir()
    with get_db() as source, closing(sqlite3.connect(path)) as target:
        source.backup(target)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("DELETE FROM gauntlet_workflows WHERE id=?", (detached,))
        conn.execute("UPDATE gauntlet_steps SET output_json=? WHERE id=?", ('{"opaque":"synthetic-private-value"}', step))
        conn.execute("UPDATE gauntlet_artifacts SET payload_json=? WHERE workflow_id=?", (b"\x00\xff\x80", detached))
        conn.execute("CREATE TABLE unrelated(k TEXT PRIMARY KEY, value BLOB) WITHOUT ROWID")
        conn.execute("INSERT INTO unrelated VALUES('Other ledger', x'0001FF')")
        conn.execute("CREATE VIEW unrelated_projection AS SELECT value FROM unrelated")
        conn.execute("INSERT INTO kv(key, value) VALUES('secret-field', 'synthetic-private-value')")
    return path


def _tables(path: Path) -> dict[str, list[tuple]]:
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
        tables: dict[str, list[tuple]] = {}
        for _, name, kind, _, without_rowid, _ in conn.execute("PRAGMA table_list"):
            if name.startswith("sqlite_") and name != "sqlite_sequence" or kind == "virtual":
                continue
            # Views expose only their projected columns. Older SQLite versions
            # can return a synthetic NULL for rowid while newer builds reject it.
            columns = "*" if kind == "view" or without_rowid else "rowid,*"
            tables[name] = conn.execute(f'SELECT {columns} FROM "{name}" ORDER BY 1').fetchall()
        return tables


def test_cli_roundtrip_preserves_all_rows_and_recovers_the_original_bytes(snapshot: Path) -> None:
    original = _hash(snapshot)
    before = _tables(snapshot)
    assert before["unrelated_projection"] == [(b"\x00\x01\xff",)]
    inspection = _run("inspect", snapshot)
    assert inspection["detached"]["gauntlet_steps"] >= 1
    assert inspection["detached"]["gauntlet_events"] >= 1
    assert inspection["detached"]["gauntlet_artifacts"] == 1
    repair = snapshot.parent / "repaired"
    result = _run("repair", snapshot, repair)
    assert result["detached"] == inspection["detached"]
    assert _hash(snapshot) == original
    repaired = repair / "forven.db"
    after = _tables(repaired)
    assert set(after).difference(before) == {"recovery_" + name for name in _CHILDREN} | {"recovery_gauntlet_manifest"}
    for name in _CHILDREN:
        original_rows = before.pop(name)
        active = after.pop(name)
        recovered = after.pop("recovery_" + name)
        # recovery table rowid aliases its first field, source_rowid.
        assert sorted(active + [row[1:] for row in recovered]) == original_rows
        assert len(recovered) == inspection["detached"][name]
    provenance = json.loads(after.pop("recovery_gauntlet_manifest")[0][-1])
    assert provenance["source_sha256"] == original
    assert set(provenance["source_schema"]) >= set(_CHILDREN)
    assert after == before
    with closing(sqlite3.connect(repaired.as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert not any(_run("inspect", repaired)["detached"].values())
    assert not list(repair.glob("forven.db-*"))
    if os.name == "posix":
        assert not any(p.stat().st_mode & 0o077 for p in (repair, *repair.iterdir()))
    saved = _hash(repaired)
    reverse = snapshot.parent / "reversed"
    _run("reverse", repaired, reverse)
    assert _hash(repaired) == saved
    assert _hash(reverse / "forven.db") == original
    assert _run("inspect", reverse / "forven.db") == inspection


@pytest.mark.parametrize("kind", ["path", "symlink", "hardlink", "parent", "wal", "shm", "journal", "profile",
                                   "output", "output_alias", "sidecar_link", "corrupt"])
def test_only_private_standalone_snapshots_and_new_output_folders_are_accepted(
    snapshot: Path, forven_db: Path, kind: str,
) -> None:
    source, destination = snapshot, snapshot.parent / "new"
    if kind == "path":
        source = forven_db
    elif kind in {"symlink", "hardlink"}:
        source = snapshot.with_name("alias.db")
        try:
            source.symlink_to(snapshot) if kind == "symlink" else source.hardlink_to(snapshot)
        except OSError as error:
            pytest.fail(f"Could not create the link required by the safety test: {error}")
    elif kind in {"parent", "output_alias"}:
        alias = snapshot.parent.with_name("alias")
        alias.symlink_to(snapshot.parent, target_is_directory=True)
        if kind == "parent":
            source = alias / snapshot.name
        else:
            destination = alias / "new"
    elif kind in {"wal", "shm", "journal"}:
        Path(f"{snapshot}-{kind}").write_bytes(b"not a standalone snapshot")
    elif kind == "sidecar_link":
        Path(f"{snapshot}-wal").symlink_to(snapshot.parent / "missing")
    elif kind == "profile":
        (snapshot.parent / "workspace").mkdir()
    elif kind == "output":
        destination.mkdir()
    else:
        source.write_bytes(b"not a database")
    original = _hash(source)
    prior = set(snapshot.parent.iterdir())
    _run("repair", source, destination, ok=False)
    assert _hash(source) == original and set(snapshot.parent.iterdir()) == prior


@pytest.mark.parametrize("damage", ["unrelated_fk", "foreign_step", "trigger", "collision"])
def test_unrelated_or_ambiguous_history_refuses_the_whole_transform(snapshot: Path, damage: str) -> None:
    with closing(sqlite3.connect(snapshot)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=OFF")
        if damage == "unrelated_fk":
            conn.execute("CREATE TABLE bad(id TEXT REFERENCES strategies(id))")
            conn.execute("INSERT INTO bad VALUES('missing')")
        elif damage == "foreign_step":
            conn.execute("""UPDATE gauntlet_artifacts SET step_id=(SELECT id FROM gauntlet_steps
                            WHERE workflow_id NOT IN (SELECT id FROM gauntlet_workflows) LIMIT 1)
                            WHERE workflow_id IN (SELECT id FROM gauntlet_workflows)""")
        elif damage == "trigger":
            conn.execute("""CREATE TRIGGER move_damage AFTER DELETE ON gauntlet_steps
                            BEGIN DELETE FROM unrelated; END""")
        else:
            conn.execute("CREATE TABLE recovery_gauntlet_steps(opaque BLOB)")
    digest = _hash(snapshot)
    dest = snapshot.parent / "new"
    _run("repair", snapshot, dest, ok=False)
    assert _hash(snapshot) == digest and not dest.exists()
    assert list(snapshot.parent.iterdir()) == [snapshot]


def test_active_snapshot_transaction_is_rejected_without_changing_state(snapshot: Path) -> None:
    with closing(sqlite3.connect(snapshot)) as conn:
        conn.execute("PRAGMA journal_mode=DELETE")
        # Closing any descriptor to this inode after BEGIN would drop this
        # process's POSIX byte-range locks behind SQLite's back.
        digest = _hash(snapshot)
        conn.execute("BEGIN IMMEDIATE")
        assert not Path(f"{snapshot}-journal").exists()
        _run("inspect", snapshot, ok=False)
        _run("repair", snapshot, snapshot.parent / "new", ok=False)
        assert conn.in_transaction
        conn.rollback()
    assert _hash(snapshot) == digest


@pytest.mark.parametrize("file", ["forven.db", "manifest.json", "undo.bin"])
def test_reversal_rejects_changes_to_either_payload_or_manifest(snapshot: Path, file: str) -> None:
    root, dest = snapshot.parent / "repair", snapshot.parent / "reverse"
    _run("repair", snapshot, root)
    with (root / file).open("r+b") as handle:
        handle.seek(-1, os.SEEK_END)
        prior = handle.read()
        handle.seek(-1, os.SEEK_END)
        handle.write(bytes([prior[0] ^ 1]))
    digest = _hash(root / file)
    _run("reverse", root / "forven.db", dest, ok=False)
    assert _hash(root / file) == digest and not dest.exists()


def test_multiple_orphan_groups_and_multi_block_payloads_roundtrip(snapshot: Path) -> None:
    """Measure the reported defect distribution using only generated fixture records."""
    with closing(sqlite3.connect(snapshot)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=OFF")
        broken = conn.execute(
            "SELECT workflow_id FROM gauntlet_steps WHERE workflow_id NOT IN (SELECT id FROM gauntlet_workflows)"
        ).fetchone()[0]
        for i in range(12):
            conn.execute(
                """INSERT INTO gauntlet_steps(id,workflow_id,step_key,order_index,updated_at)
                   SELECT ?||id,?,step_key,order_index,updated_at FROM gauntlet_steps WHERE workflow_id=?""",
                (f"s{i:02d}", f"orphan{i:02d}", broken),
            )
        conn.executemany(
            """INSERT INTO gauntlet_events(workflow_id,event_type,created_at)
               VALUES(?, 'history', '2026-01-01')""",
            [(f"orphan{i % 12:02d}",) for i in range(32)],
        )
        conn.executemany(
            """INSERT INTO gauntlet_artifacts(workflow_id,artifact_type,payload_json,created_at)
               VALUES(?, 'history', ?, '2026-01-01')""",
            [(f"orphan{i:02d}", "π" * (530000 if i == 0 else 13)) for i in range(8)],
        )
    expected = {"gauntlet_events": 33, "gauntlet_artifacts": 9, "gauntlet_steps": 156}
    destination = snapshot.parent / "repaired"
    digest = _hash(snapshot)
    assert _run("repair", snapshot, destination)["detached"] == expected
    assert _run("reverse", destination / "forven.db", snapshot.parent / "reverse")["detached"] == expected
    assert _hash(snapshot.parent / "reverse" / "forven.db") == _hash(snapshot) == digest


def test_repair_does_not_change_a_clean_snapshot_or_publish_a_second_time(snapshot: Path) -> None:
    root = snapshot.parent / "repair"
    _run("repair", snapshot, root)
    repaired = root / "forven.db"
    digest = _hash(repaired)
    _run("repair", repaired, snapshot.parent / "unnecessary", ok=False)
    _run("repair", snapshot, root, ok=False)
    assert _hash(repaired) == digest
    assert not (snapshot.parent / "unnecessary").exists()


def test_empty_sidecar_is_preserved_and_read_only_copy_is_accepted(snapshot: Path) -> None:
    if os.name == "posix":
        snapshot.chmod(0o400)
    journal = Path(f"{snapshot}-journal")
    journal.touch()
    digest = _hash(snapshot)
    _run("repair", snapshot, snapshot.parent / "new")
    assert _hash(snapshot) == digest and journal.read_bytes() == b""


def test_publication_does_not_overwrite_a_competing_empty_directory(
    snapshot: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scripts import repair_detached_gauntlet as tool

    destination = snapshot.parent / "new"
    real_publish = tool._publish

    def compete(folder: Path, target: Path) -> None:
        target.mkdir()
        real_publish(folder, target)

    monkeypatch.setattr(tool, "_publish", compete)
    with pytest.raises(tool.Refused, match="unused"):
        tool.run("repair", snapshot, destination)
    assert destination.is_dir() and not list(destination.iterdir())
    assert set(snapshot.parent.iterdir()) == {snapshot, destination}


def test_a_full_disk_or_replacement_sidecar_never_publishes_a_partial_database(
    snapshot: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scripts import repair_detached_gauntlet as tool

    destination = snapshot.parent / "new"
    digest = _hash(snapshot)
    original = tool._write_undo

    def full(*args: object) -> None:
        raise OSError("Disk full")

    monkeypatch.setattr(tool, "_write_undo", full)
    with pytest.raises(OSError, match="Disk full"):
        tool.run("repair", snapshot, destination)
    assert set(snapshot.parent.iterdir()) == {snapshot}

    wal = Path(f"{snapshot}-wal")

    def sidecar(*args: object) -> tuple[str, str]:
        result = original(*args)
        wal.write_bytes(b"new writer")
        return result

    monkeypatch.setattr(tool, "_write_undo", sidecar)
    with pytest.raises(tool.Refused, match="sidecar"):
        tool.run("repair", snapshot, destination)
    assert set(snapshot.parent.iterdir()) == {snapshot, wal} and _hash(snapshot) == digest


def test_snapshot_compares_creation_and_change_times_separately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Windows can expose creation time on the path and change time on the open handle."""
    from types import SimpleNamespace

    from scripts import repair_detached_gauntlet as tool

    path = tmp_path / "offline.bin"
    path.write_bytes(b"offline")
    actual = path.lstat()
    identity = dict(st_mode=actual.st_mode, st_nlink=1, st_dev=actual.st_dev, st_ino=actual.st_ino,
                    st_size=actual.st_size, st_mtime_ns=actual.st_mtime_ns, st_file_attributes=0)
    by_path = SimpleNamespace(**identity, st_birthtime_ns=100, st_ctime_ns=100)
    by_handle = SimpleNamespace(**identity, st_birthtime_ns=100, st_ctime_ns=200)
    original = Path.lstat
    monkeypatch.setattr(Path, "lstat", lambda self: by_path if self == path else original(self))
    monkeypatch.setattr(tool.os, "fstat", lambda fd: by_handle)
    with tool._input_file(path) as handle:
        assert handle.read() == b"offline"
    with pytest.raises(tool.Refused, match="changed during"):
        with tool._input_file(path):
            by_handle.st_ctime_ns += 1
    with pytest.raises(tool.Refused, match="changed during"):
        with tool._input_file(path):
            by_path.st_ctime_ns += 1
    by_path.st_ctime_ns = 100
    by_handle.st_birthtime_ns += 1
    with pytest.raises(tool.Refused, match="Input changed"):
        with tool._input_file(path):
            pytest.fail("A replacement file was accepted")
