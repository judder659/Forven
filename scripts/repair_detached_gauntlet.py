"""Preserve detached Gauntlet rows in a new, reversible offline snapshot.

Never import Forven here. Application imports can create or migrate a profile.
See docs/REPAIR_DETACHED_GAUNTLET.md for supported inputs and recovery.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import struct
import sys
import tempfile
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import BinaryIO

_CHILDREN = ("gauntlet_events", "gauntlet_artifacts", "gauntlet_steps")
_PARENT = "gauntlet_workflows"
_ARCHIVE = "recovery_gauntlet_manifest"
_VERSION = 1
_PAGE = 4096
_BLOCK = struct.Struct(">QI")
_PRIVATE_NAMES = {".forven", ".juddex", ".judex", ".forven_home"}


class Refused(ValueError):
    """A recoverable condition that may be reported without printing private data."""


def _require(condition: object, message: str) -> None:
    if not condition:
        raise Refused(message)


def _canonical(path: Path) -> Path:
    raw = path.expanduser()
    _require(".." not in raw.parts, "Use a canonical path without parent traversal.")
    path = raw.absolute()
    _require(not _PRIVATE_NAMES.intersection(part.lower() for part in path.parts),
             "Use a standalone copy outside profile directories.")
    home = os.environ.get("FORVEN_HOME")
    if home:
        _require(not path.is_relative_to(Path(home).expanduser().resolve()),
                 "Move the snapshot and output outside FORVEN_HOME.")
    for item in (*reversed(path.parents), path):
        if os.path.lexists(item):
            info = item.lstat()
            _require(not stat.S_ISLNK(info.st_mode) and not getattr(info, "st_reparse_tag", 0),
                     "Symlinks and junctions are not supported. Use a direct private path.")
    _require(path.resolve() == path, "Use a canonical standalone snapshot path.")
    _require(not any(os.path.lexists(path.parent / marker) for marker in
                     ("workspace", "forven_lab.db", "bot-memory.sqlite3", "auth.json", ".env")),
             "The directory looks like a profile. Use a standalone snapshot in a separate folder.")
    return path


def _identity(info: os.stat_result) -> tuple[int, ...]:
    _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "Input must be a regular file without aliases.")
    # On Windows, lstat can report creation time as ctime while fstat
    # reports change time. Compare creation times across the two APIs and
    # check each API's own ctime for changes throughout the read.
    stamp = info.st_ctime_ns
    if hasattr(info, "st_file_attributes"):
        stamp = getattr(info, "st_birthtime_ns", stamp)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, stamp


def _no_sidecars(path: Path) -> None:
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = path.with_name(path.name + suffix)
        if os.path.lexists(sidecar):
            info = sidecar.lstat()
            _require(_identity(info) and not info.st_size and not getattr(info, "st_reparse_tag", 0),
                     "A SQLite sidecar is present. Make a fresh standalone backup. Do not remove sidecars.")


@contextmanager
def _input_file(path: Path, *, database: bool = False) -> Iterator[BinaryIO]:
    """Refuse writers and aliases before reading, then prove the same source stayed in place."""
    path = _canonical(path)
    original = path.lstat()
    before = _identity(original)
    if database:
        _no_sidecars(path)
    flags = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    # POSIX exclusive byte-range locks need a writable descriptor. The Python
    # stream is read-only and all SQLite reads of the source are immutable.
    try:
        fd = os.open(path, flags | (os.O_RDWR if database else os.O_RDONLY))
        exclusive = True
    except PermissionError:
        fd = os.open(path, flags | os.O_RDONLY)
        exclusive = False
    with os.fdopen(fd, "rb") as source:
        opened = os.fstat(fd)
        _require(before == _identity(opened), "Input changed. Make a fresh offline copy.")
        path_ctime, handle_ctime = original.st_ctime_ns, opened.st_ctime_ns
        if database:
            try:
                # SQLite's pending, reserved and shared byte ranges. Closing the
                # descriptor releases the advisory lock even on interruption.
                if os.name == "nt":
                    import msvcrt
                    source.seek(0x40000000)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 512)
                    source.seek(0)
                else:
                    import fcntl
                    lock = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
                    fcntl.lockf(fd, lock | fcntl.LOCK_NB, 512, 0x40000000)
            except OSError as error:
                raise Refused("The snapshot is busy. Close other programs and make an offline copy.") from error
            _require(source.read(16) == b"SQLite format 3\0", "Supply an intact standalone SQLite snapshot.")
            source.seek(0)
        yield source
        if database:
            _no_sidecars(path)
        final_handle = os.fstat(fd)
        final_path = _canonical(path).lstat()
        _require(
            before == _identity(final_handle) == _identity(final_path)
            and handle_ctime == final_handle.st_ctime_ns and path_ctime == final_path.st_ctime_ns,
            "Input changed during verification. Start from a fresh offline copy.",
        )


def _encoded(data: object) -> bytes:
    return (json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode()


def _sha(source: BinaryIO) -> str:
    source.seek(0)
    return hashlib.file_digest(source, "sha256").hexdigest()


def _check(db: sqlite3.Connection) -> dict[str, list[int]]:
    db.execute("PRAGMA trusted_schema=OFF")
    _require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)],
             "SQLite integrity failed. Use a verified backup.")
    required = {*_CHILDREN, _PARENT, "strategies"}
    names = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    _require(required <= names, "The snapshot does not contain the Forven Gauntlet schema.")
    parents: dict[str, int] = {}
    for table in _CHILDREN:
        keys = [key[0] for key in db.execute(f"PRAGMA foreign_key_list({table})")
                if key[2:5] == (_PARENT, "workflow_id", "id")]
        _require(len(keys) == 1, "Unexpected Gauntlet schema. Keep the original snapshot and review the keys.")
        parents[table] = keys[0]
    ids: dict[str, list[int]] = {table: [] for table in _CHILDREN}
    for table, rowid, parent, key_id in db.execute("PRAGMA foreign_key_check"):
        _require(parent == _PARENT and parents.get(table) == key_id and type(rowid) is int,
                 "Unrelated foreign key violation. Restore a matching backup or review the source independently.")
        ids[table].append(rowid)
    for rows in ids.values():
        rows.sort()
    return ids


def _summary(ids: dict[str, list[int]]) -> dict:
    return {"detached": {name: len(rows) for name, rows in ids.items()},
            "rowids_sha256": hashlib.sha256(_encoded(ids)).hexdigest()}


def _inspect(path: Path) -> dict:
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        return _summary(_check(db))


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _preserve(db: sqlite3.Connection, table: str, rows: list[int]) -> None:
    """Copy each original storage class exactly, with an explicit source rowid."""
    fields = db.execute(f"PRAGMA table_xinfo({table})").fetchall()
    _require(all(not col[6] and col[1].lower() not in {"rowid", "_rowid_", "oid", "source_rowid"} for col in fields),
             "Unsupported rowid or generated column. Preserve the original for review.")
    columns = [_quote(field[1]) for field in fields]
    archive = "recovery_" + table
    # No column affinity in the archive. SQLite must not reinterpret numbers in
    # strings or parse (and rewrite) legacy JSON, malformed text or binary data.
    db.execute(f"CREATE TABLE {archive}(source_rowid INTEGER PRIMARY KEY, {', '.join(columns)})")
    copied = db.executemany(
        f"""INSERT INTO {archive} SELECT rowid,* FROM {table} AS original
            WHERE rowid=? AND NOT EXISTS (SELECT 1 FROM gauntlet_workflows w WHERE w.id=original.workflow_id)""",
        ((key,) for key in rows),
    )
    _require(copied.rowcount == len(rows), "Missing workflow references changed during verification.")
    matches = " AND ".join(
        f"(a.{col} IS b.{col} COLLATE BINARY AND typeof(a.{col})=typeof(b.{col}))" for col in columns
    )
    count = db.execute(f"""SELECT COUNT(*) FROM {archive} AS a JOIN {table} AS b
                           ON b.rowid=a.source_rowid WHERE {matches}""").fetchone()[0]
    _require(count == len(rows), "A preserved value differs from the source. No output was published.")


def _repair(path: Path, source_hash: str) -> dict:
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        _require(db.execute("PRAGMA foreign_keys").fetchone() == (1,), "Foreign key enforcement is required.")
        db.execute("BEGIN IMMEDIATE")
        ids = _check(db)
        _require(any(ids.values()), "No detached Gauntlet evidence found. No repair needed.")
        _require(not db.execute("SELECT 1 FROM sqlite_schema WHERE lower(name) GLOB 'recovery_gauntlet_*'").fetchone(),
                 "Recovery tables already exist. Keep the previous recovery folder and use the original backup.")
        schema = {name: sql for name, sql in db.execute("SELECT name,sql FROM sqlite_schema WHERE type='table'")
                  if name in {*_CHILDREN, _PARENT, "strategies"}}
        _require(not any(row[0] in _CHILDREN for row in db.execute("SELECT lower(tbl_name) FROM sqlite_schema WHERE type='trigger'")),
                 "A trigger could modify other records. Review the snapshot before repair.")
        summary = _summary(ids)
        metadata = {
            **summary, "version": _VERSION, "source_sha256": source_hash, "source_schema": schema,
            **{key: db.execute(f"PRAGMA {key}").fetchone()[0] for key in ("user_version", "application_id", "schema_version")},
        }
        baseline = db.total_changes
        for table, rows in ids.items():
            _preserve(db, table, rows)
        db.execute(f"CREATE TABLE {_ARCHIVE} (metadata_json TEXT NOT NULL)")
        db.execute(f"INSERT INTO {_ARCHIVE} VALUES(?)", (_encoded(metadata).decode(),))
        # Delete dependants first, so ON DELETE SET NULL cannot silently
        # rewrite a detached event or artifact's original step_id.
        for table, rows in ids.items():
            changed = db.execute(f"DELETE FROM {table} WHERE rowid IN (SELECT source_rowid FROM recovery_{table})")
            _require(changed.rowcount == len(rows), "Unexpected recovery row count. Check the original snapshot.")
        _require(db.total_changes - baseline == 1 + 2 * sum(map(len, ids.values())),
                 "The detached evidence has dependent records. Review the snapshot without changing it.")
        _require(not db.execute("PRAGMA foreign_key_check").fetchone(), "The result still has foreign key violations.")
    _no_sidecars(path)
    _require(not any(_inspect(path)["detached"].values()), "The recovered database did not verify.")
    return summary


def _write_undo(source: BinaryIO, target: Path, undo: Path) -> tuple[str, str]:
    """Store original pages changed by SQLite, including the physical header."""
    source.seek(0)
    repaired_hash = hashlib.sha256()
    with target.open("rb") as repaired, undo.open("xb") as delta:
        offset = 0
        while True:
            old = source.read(1 << 20)
            new = repaired.read(1 << 20)
            if not old and not new:
                break
            repaired_hash.update(new)
            if old != new:
                for index in range(0, len(old), _PAGE):
                    block = old[index:index + _PAGE]
                    if block != new[index:index + _PAGE]:
                        delta.write(_BLOCK.pack(offset + index, len(block)))
                        delta.write(block)
            offset += len(old)
    with undo.open("rb") as stream:
        return repaired_hash.hexdigest(), _sha(stream)


def _reverse(path: Path, target: Path, input_hash: str) -> dict:
    with _input_file(path.with_name("manifest.json")) as stream:
        raw = stream.read(1 << 20)
        _require(not stream.read(1), "The recovery manifest is unexpectedly large.")
    manifest = json.loads(raw)
    _require(isinstance(manifest, dict) and _encoded(manifest) == raw and manifest.get("version") == _VERSION
             and manifest.get("operation") == "repair" and manifest.get("output_sha256") == input_hash,
             "Use the unmodified repair output and its matching manifest.")
    size = manifest.get("source_size")
    with _input_file(path.with_name("undo.bin")) as delta, target.open("r+b") as output:
        _require(_sha(delta) == manifest.get("undo_sha256"), "Use the original undo file from this recovery.")
        _require(type(size) is int and 0 < size <= target.stat().st_size + os.fstat(delta.fileno()).st_size,
                 "Invalid source size. Check the recovery manifest.")
        delta.seek(0)
        end = 0
        while record := delta.read(_BLOCK.size):
            _require(len(record) == _BLOCK.size, "Truncated undo file.")
            offset, length = _BLOCK.unpack(record)
            _require(offset >= end and not offset % _PAGE and length == min(_PAGE, size - offset) and length > 0,
                     "Invalid undo record. Use the original recovery folder.")
            data = delta.read(length)
            _require(len(data) == length, "Truncated undo record.")
            output.seek(offset)
            output.write(data)
            end = offset + length
        output.truncate(size)
    with target.open("rb") as restored:
        _require(_sha(restored) == manifest.get("source_sha256"), "Restored file differs from the original snapshot.")
    summary = _inspect(target)
    _require(all(summary[key] == manifest.get(key) for key in summary), "Historical defect set does not match.")
    return {**summary, "output_sha256": manifest["source_sha256"]}


def _publish(folder: Path, destination: Path) -> None:
    """Atomically publish the private directory without replacing an existing entry."""
    _require(not os.path.lexists(destination), "Choose a new, unused output directory.")
    for path in folder.iterdir():
        _require(path.name in {"forven.db", "manifest.json", "undo.bin"}, "Unexpected recovery sidecar.")
        with path.open("r+b") as stream:
            os.fsync(stream.fileno())
    if os.name == "nt":
        os.rename(folder, destination)  # Windows rename refuses an existing target.
        return
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin" and hasattr(libc, "renamex_np"):
        result = libc.renamex_np(os.fsencode(folder), os.fsencode(destination), 4)  # RENAME_EXCL
    elif hasattr(libc, "renameat2"):
        result = libc.renameat2(-100, os.fsencode(folder), -100, os.fsencode(destination), 1)  # RENAME_NOREPLACE
    else:
        raise Refused("Atomic no-replace directory publication is unavailable on this system.")
    _require(result == 0, "Could not publish the recovery folder. Check available space and use a new local directory.")


def run(operation: str, source_path: Path, destination: Path | None = None) -> dict:
    """Transform an offline file entirely within a private sibling of the new output."""
    path = _canonical(source_path)
    if operation == "inspect":
        with _input_file(path, database=True):
            return _inspect(path)
    _require(destination is not None and operation in {"repair", "reverse"}, "Supply a new output directory.")
    destination = _canonical(destination)
    _require(destination.parent.is_dir() and not os.path.lexists(destination),
             "Choose an unused output directory under an existing private folder.")
    scratch = Path(tempfile.mkdtemp(prefix=".gauntlet-recovery-", dir=destination.parent))
    try:
        target = scratch / "forven.db"
        with _input_file(path, database=True) as source:
            digest = hashlib.sha256()
            with target.open("xb") as copy:
                while chunk := source.read(1 << 20):
                    digest.update(chunk)
                    copy.write(chunk)
            size = source.tell()
            original = digest.hexdigest()
            if operation == "repair":
                result = _repair(target, original)
                repaired_hash, undo_hash = _write_undo(source, target, scratch / "undo.bin")
                result.update(output_sha256=repaired_hash, undo_sha256=undo_hash)
            else:
                result = _reverse(path, target, original)
        result.update(source_sha256=original, source_size=size, operation=operation, version=_VERSION)
        (scratch / "manifest.json").write_bytes(_encoded(result))
        _publish(scratch, destination)
        return result
    finally:
        if scratch.exists():
            shutil.rmtree(scratch)


def main() -> int:
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="operation", required=True)
    for name in ("inspect", "repair", "reverse"):
        command = commands.add_parser(name)
        command.add_argument("snapshot", type=Path)
        if name != "inspect":
            command.add_argument("new_directory", type=Path)
    args = parser.parse_args()
    try:
        result = run(args.operation, args.snapshot, getattr(args, "new_directory", None))
    except (OSError, sqlite3.Error, ValueError, RecursionError, OverflowError) as exc:
        message = str(exc) if isinstance(exc, Refused) else (
            "Could not verify the offline snapshot. Check the folder, file integrity, permissions and available space."
        )
        print(json.dumps({"ok": False, "error": message}))
        return 2
    print(json.dumps({"ok": True, **result}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
