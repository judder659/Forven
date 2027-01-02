"""Read a bounded SQLite snapshot without a second database on either disk.

Use SQLite's pager, including the WAL, in a separate read-only process. The
stdlib build need not expose sqlite_dbpage. The shell bundled with APSW does.
One transaction covers the integrity check, dimensions and every page. A
stalled network write must not pin that transaction indefinitely.
"""

from __future__ import annotations

import binascii
import os
import shutil
import subprocess
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

from forven import result_artifacts
from forven.storage_archive.codec import _CHUNK, ArchiveError

_INVALID = "The database snapshot failed its SQLite checks. Check database integrity and retry."
_READER = "The SQLite snapshot reader is unavailable. Repair the Forven installation and retry."
_TIMEOUT = "The remote backup timed out. Check the archive drive and retry."
_RESERVE = "Remote backup stopped to preserve free space for the working database and its write log."

# Never concatenate a filename, passphrase, configuration value or database
# content into the SQL. Plaintext pages go only to the anonymous pipe.
# Read in page order first so the OS can read ahead on a cold database.
# quick_check walks B-trees in logical order and can otherwise spend most of
# the backup deadline waiting for random reads. Require its result before
# completing the encrypted stream, still inside the same read transaction.
_QUERY = """
PRAGMA trusted_schema=OFF;
PRAGMA query_only=ON;
BEGIN;
SELECT EXISTS(SELECT 1 FROM sqlite_schema WHERE type='table');
PRAGMA page_size;
PRAGMA page_count;
SELECT pgno,hex(data) FROM sqlite_dbpage('main');
PRAGMA quick_check(1);
COMMIT;
"""


def _reader(source: Path) -> subprocess.Popen[bytes]:
    try:
        from apsw.sqlite_extra import path

        return subprocess.Popen(
            [
                str(path("sqlite3_shell")),
                "-batch",
                "-bail",
                "-init",
                os.devnull,
                "-safe",
                "-readonly",
                "-noheader",
                "-list",
                "-separator",
                "|",
                str(source),
                _QUERY,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=256 * 1024,
            env={
                k: os.environ[k]
                for k in ("SystemRoot", "WINDIR", "TEMP", "TMP", "TMPDIR")
                if k in os.environ
            },
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (ImportError, LookupError, OSError, ValueError, RuntimeError):
        raise ArchiveError(_READER) from None


def _dimensions(stream: BinaryIO) -> tuple[int, int]:
    try:
        if stream.readline(64).strip() != b"1":
            raise ArchiveError(_INVALID)
        width = int(stream.readline(64))
        count = int(stream.readline(64))
        if (
            not 512 <= width <= 65536
            or width & (width - 1)
            or not 0 < count <= 0xFFFFFFFE
        ):
            raise ArchiveError(_INVALID)
        return width, count
    except ValueError:
        raise ArchiveError(_INVALID) from None


def _blocks(stream: BinaryIO, width: int, count: int) -> Iterator[bytes]:
    block = bytearray()
    for number in range(1, count + 1):
        index, _, data = stream.readline(width * 2 + 32).rstrip(b"\r\n").partition(b"|")
        if index != str(number).encode() or len(data) != width * 2:
            raise ArchiveError(_INVALID)
        try:
            page = binascii.unhexlify(data)
        except binascii.Error:
            raise ArchiveError(_INVALID) from None
        if number == 1 and (
            not page.startswith(b"SQLite format 3\x00")
            or int.from_bytes(page[16:18], "big") != (1 if width == 65536 else width)
        ):
            raise ArchiveError(_INVALID)
        block.extend(page)
        if len(block) == _CHUNK:
            yield bytes(block)
            block.clear()
    if block:
        yield bytes(block)
    if stream.readline(64).rstrip(b"\r\n") != b"ok" or stream.read(1):
        raise ArchiveError(_INVALID)


def check_time(deadline: float) -> None:
    if time.monotonic() >= deadline:
        raise ArchiveError(_TIMEOUT)


def _check(source: Path, reserve: int, deadline: float) -> None:
    check_time(deadline)
    if shutil.disk_usage(source.parent).free < reserve:
        raise ArchiveError(_RESERVE)


def _identity(source: Path) -> os.stat_result:
    if not result_artifacts.safe_directory(source.parent):
        raise ArchiveError(_INVALID)
    info = source.lstat()
    if not result_artifacts._single_file(info):
        raise ArchiveError(_INVALID)
    for suffix in ("-wal", "-shm", "-journal"):
        try:
            sidecar = Path(str(source) + suffix).lstat()
        except FileNotFoundError:
            continue
        if not result_artifacts._single_file(sidecar):
            raise ArchiveError(_INVALID)
    return info


@contextmanager
def stream(
    source: Path,
    reserve: int,
    deadline: float,
) -> Iterator[tuple[int, Iterator[bytes]]]:
    source = source.absolute()
    expected = _identity(source)
    _check(source, reserve, deadline)
    process = _reader(source)
    done = threading.Event()
    aborted: list[ArchiveError] = []

    def watch() -> None:
        while not done.wait(min(1, max(0, deadline - time.monotonic()))):
            try:
                _check(source, reserve, deadline)
            except (OSError, ArchiveError) as exc:
                aborted.append(
                    exc if isinstance(exc, ArchiveError) else ArchiveError(_RESERVE)
                )
                process.kill()
                return

    watchdog = threading.Thread(
        target=watch, daemon=True, name="forven-snapshot-reserve"
    )
    assert process.stdout is not None
    try:
        watchdog.start()
        width, count = _dimensions(process.stdout)
        blocks = _blocks(process.stdout, width, count)
        yield width * count, blocks
        if next(blocks, None) is not None or process.wait(timeout=5) != 0:
            raise ArchiveError(_INVALID)
        if not os.path.samestat(expected, _identity(source)):
            raise ArchiveError(_INVALID)
        _check(source, reserve, deadline)
    except subprocess.TimeoutExpired:
        raise ArchiveError(_TIMEOUT) from None
    finally:
        done.set()
        if watchdog.is_alive():
            watchdog.join()
        if process.poll() is None:
            process.kill()
        process.stdout.close()
        process.wait()
        if aborted:
            raise aborted[0]
