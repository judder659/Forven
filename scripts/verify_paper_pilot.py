"""Check a paper pilot's timing, daily restores, accounting and handback. No release authority."""

from __future__ import annotations

import argparse
from collections.abc import Iterator
from datetime import datetime, timedelta
import hashlib
from io import BytesIO
import json
import math
import os
from pathlib import Path
import re
import subprocess
import time

ROOT = Path(__file__).resolve().parents[1]
SOURCES = ("forven", "templates/workspace", "pyproject.toml", "tests/__init__.py",
           "tests/mission_paper_helpers.py", "scripts/paper_pilot_workload.py")
DAY = 86400
WEEK = 7 * DAY
MAX_GAP = 60
STARTUP_LIMIT = 120
INTERVAL = 300
FIELDS = set("""run_id revision mode seq at elapsed_s event runner restored outcome paper_id comparison_id
                tape_start released_at checked_at
                created_at rss cpu_s read_ms db_bytes wal_bytes calls debits tokens microusd active ticks trades""".split())


def _check(ok: object, reason: str) -> None:
    if not ok:
        raise ValueError(reason)


def include_source(name: str) -> bool:
    return not name.startswith("forven/strategies/custom/") and (
        name.endswith(".py") or name in ("pyproject.toml", "forven/_release_version.txt", "forven/param_allow_list.json")
        or (name.startswith("templates/workspace/") and name.endswith(".md")))


def committed_sources(revision: str) -> Iterator[tuple[str, bytes]]:
    """Read raw local objects without consulting working files, replacement refs or checkout filters."""
    def git(*args: str, data: bytes | None = None) -> bytes:
        try:
            return subprocess.check_output(["git", "--no-replace-objects", *args], cwd=ROOT, input=data,
                                           env={**os.environ, "GIT_ALLOW_PROTOCOL": "", "GIT_NO_LAZY_FETCH": "1"},
                                           stderr=subprocess.PIPE)
        except subprocess.CalledProcessError as exc:
            raise ValueError("Candidate commit and source objects must be available locally") from exc

    _check(_hex(revision, 40) and git("cat-file", "-t", revision) == b"commit\n", "Expected a candidate commit")
    objects = {}
    for entry in git("ls-tree", "-rz", "--full-tree", revision, "--", *SOURCES).split(b"\x00"):
        if not entry:
            continue
        metadata, raw = entry.split(b"\t", 1)
        name = raw.decode()
        if include_source(name):
            mode, kind, oid = metadata.split()
            _check(mode in (b"100644", b"100755") and kind == b"blob" and not Path(name).is_absolute()
                   and ".." not in Path(name).parts and "\\" not in name, "Unexpected candidate source")
            objects[name] = oid
    _check("scripts/paper_pilot_workload.py" in objects, "Missing committed workload")
    ordered = sorted(objects.items())
    batch = BytesIO(git("cat-file", "--batch", data=b"".join(oid + b"\n" for _, oid in ordered)))
    for name, oid in ordered:
        header = batch.readline().split()
        _check(len(header) == 3 and header[:2] == [oid, b"blob"], "Missing committed source")
        content = batch.read(int(header[2]))
        _check(batch.read(1) == b"\n", "Incomplete committed source")
        yield name, content


def _digest(files: Iterator[tuple[str, bytes]]) -> str:
    digest = hashlib.sha256()
    for name, content in files:
        digest.update(hashlib.sha256(content).digest() + name.encode() + b"\x00")
    return digest.hexdigest()


def _copied_sources(root: Path) -> Iterator[tuple[str, bytes]]:
    _check(root.resolve() == root.absolute() and root.is_dir(), "Missing or linked source")
    for path in sorted(root.rglob("*"), key=lambda p: p.relative_to(root).as_posix()):
        _check(not path.is_symlink(), "Linked source")
        if path.is_dir():
            continue
        _check(path.is_file() and path.stat().st_nlink == 1, "Unexpected source object")
        yield path.relative_to(root).as_posix(), path.read_bytes()
    _check((root / "scripts/paper_pilot_workload.py").exists(), "Missing workload")


def source_digest(root: Path) -> str:
    """Fingerprint only the copied source. Operational data lives in sibling directories."""
    return _digest(_copied_sources(root))


def _unique(pairs: list[tuple]) -> dict:
    result = dict(pairs)
    _check(len(pairs) == len(result), "Duplicate JSON field")
    return result


def _record(raw: bytes) -> dict:
    result = json.loads(raw, object_pairs_hook=_unique)
    _check(type(result) is dict, "Invalid record")
    return result


def _number(record: dict, key: str) -> float:
    value = record.get(key)
    _check(type(value) in (int, float) and 0 <= value < 1e18 and math.isfinite(value), f"Invalid {key}")
    return value


def _hex(value: object, length: int = 32) -> bool:
    return type(value) is str and re.fullmatch(f"[0-9a-f]{{{length}}}", value) is not None


def _replay(row: dict, previous: dict, start: float, at: float) -> None:
    origin, released, checked = (_number(row, k) for k in ("tape_start", "released_at", "checked_at"))
    _check(start <= released <= at and at - released <= MAX_GAP, "Stale or future replay release")
    if previous:
        _check(origin == previous["tape_start"] and previous["at"] < released, "Reversed or changed replay clock")
    else:
        _check(origin % DAY == 0 and start // DAY <= (origin + 3 * WEEK) // DAY <= released // DAY,
               "Invalid replay origin")
    # The fixture contains three hourly scans. A and C close at 04:00 and 16:00 UTC,
    # followed by B twenty minutes later. Count exact mature rows, including at boundaries.
    age = released - origin
    periods, offset = divmod(age, 12 * 3600)
    ticks = 3 * (1 + int(age // 3600))
    trades = 3 * int(periods) + 2 * (offset >= 4 * 3600) + (offset >= 4 * 3600 + 1200)
    _check(row["ticks"] == ticks and row["trades"] == trades, "Incomplete or premature replay")
    if row["runner"] == "completed":
        _check(released <= checked <= at, "Missing current coordinator receipt")
        if previous:
            _check(INTERVAL <= checked - previous["checked_at"] <= INTERVAL + 2 * MAX_GAP,
                   "Invalid coordinator cadence")
    else:
        _check(previous and checked == previous["checked_at"] and released - checked < INTERVAL,
               "Missing or stalled coordinator receipt")
    if not previous or released // DAY != previous["released_at"] // DAY:
        _check(row["restored"], "Missing UTC daily restore")


def _samples(log: Path, state: dict, smoke: bool) -> dict:
    start, end, lifetime = (_number(state, k) for k in ("started", "ended", "duration_s"))
    _check(0 < end - start and end <= time.time() + 2 and abs(end - start - lifetime) <= 5,
           "Inconsistent or future launcher timestamps")
    digest = hashlib.sha256()
    latencies = []
    first, previous = {}, {}
    checks = peak_rss = peak_wal = 0
    with log.open("rb") as stream:
        for seq, raw in enumerate(stream):
            _check(len(raw) < 4096 and raw.endswith(b"\n") and seq < 30000, "Malformed or oversized sample")
            digest.update(raw)
            row = _record(raw)
            _check(set(row) == FIELDS and all(row[k] == state[k] for k in ("run_id", "revision", "mode")),
                   "Unrecognized sample or crossed run")
            _check(type(row["seq"]) is int and row["seq"] == seq, "Interrupted sample sequence")
            last = row["event"] == "handback"
            _check(last or row["event"] == "sample", "Unknown event")
            _check(row["runner"] in ("completed", "waiting") and type(row["restored"]) is bool, "Pilot fault")
            at, elapsed = _number(row, "at"), _number(row, "elapsed_s")
            _check(start <= at <= end and elapsed <= lifetime and elapsed <= at - start + 5, "Outside launcher lifetime")
            for key, required in (("calls", 1), ("tokens", 16), ("microusd", 0), ("debits", 2), ("active", int(not last))):
                _check(type(row[key]) is int and row[key] == required, "Cost, receipt or ownership mismatch")
            for key in ("rss", "db_bytes", "wal_bytes", "ticks", "trades"):
                _check(type(row[key]) is int and _number(row, key) >= int(key != "wal_bytes"), "Invalid usage metric")
            _number(row, "cpu_s")
            latencies.append(_number(row, "read_ms"))
            peak_rss, peak_wal = max(peak_rss, row["rss"]), max(peak_wal, row["wal_bytes"])
            if not previous:
                first = row
                _check(at - start <= STARTUP_LIMIT, "Excessive launcher startup time")
                _check(not last and row["runner"] == "completed" and row["restored"] and elapsed <= MAX_GAP,
                       "Missing initial admission or restore")
                _check(_hex(row["paper_id"]) and _hex(row["comparison_id"]) and row["paper_id"] != row["comparison_id"],
                       "Missing or repeated decision")
                _check(type(row["created_at"]) is str, "Invalid paper timestamp")
                created = datetime.fromisoformat(row["created_at"])
                _check(created.utcoffset() == timedelta(0) and start <= created.timestamp() <= at, "Invalid paper date")
                due = (created.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=8)).timestamp()
            else:
                _check(previous["event"] != "handback" and all(row[k] == first[k] for k in (
                    "paper_id", "comparison_id", "created_at")), "Spliced or extended evidence")
                _check(all(row[k] >= previous[k] for k in ("cpu_s", "ticks", "trades")), "Reversed replay")
                _check(0 < at - previous["at"] <= MAX_GAP and 0 < elapsed - previous["elapsed_s"] <= MAX_GAP
                       and abs(at - first["at"] - (elapsed - first["elapsed_s"])) <= 5, "Clock or monitoring interruption")
            _replay(row, previous, start, at)
            if row["runner"] == "completed":
                checks += 1
            _check(row["outcome"] == ("persisted" if last and not smoke else "pending"), "Invalid forward result")
            previous = row
    _check(digest.hexdigest() == state.get("sha256"), "Log digest mismatch")
    _check(previous and previous["event"] == "handback" and previous["restored"], "Missing verified handback")
    _check(end - previous["at"] <= MAX_GAP, "Interrupted launcher shutdown")
    if smoke:
        _check(len(latencies) == 2, "Unexpected smoke length")
    else:
        _check(lifetime >= WEEK and previous["elapsed_s"] >= WEEK and previous["checked_at"] >= due
               and previous["runner"] == "completed", "Incomplete seven-day forward exercise")
        _check(previous["ticks"] - first["ticks"] >= 7 * 24 * 3 and previous["trades"] - first["trades"] >= 42,
               "Insufficient replay history")
    latencies.sort()
    return {"revision": state["revision"], "mode": state["mode"], "review_required": True,
            "startup_s": first["at"] - start, "elapsed_s": previous["elapsed_s"], "samples": len(latencies), "checks": checks,
            "outcome": previous["outcome"], "cpu_s": previous["cpu_s"], "peak_rss": peak_rss, "peak_wal": peak_wal,
            "read_ms": {f"p{p}": latencies[math.ceil(len(latencies) * p / 100) - 1] for p in (50, 95, 99)}}


def verify(directory: Path, revision: str, *, smoke: bool = False) -> dict:
    report = directory / "report.json"
    log = directory / "pilot.jsonl"
    _check(directory.resolve() == directory.absolute() and all(
        p.is_file() and not p.is_symlink() and p.stat().st_nlink == 1 for p in (report, log)
    ), "Expected unlinked paper evidence")
    _check(report.stat().st_size < 16384 and log.stat().st_size < 64 * 1024 * 1024, "Oversized evidence")
    try:
        state = _record(report.read_bytes())
        _check(_hex(revision, 40) and state.get("revision") == revision and _hex(state.get("run_id")), "Wrong revision or run")
        _check(state.get("mode") == ("smoke" if smoke else "sustained"), "Pilot mode mismatch")
        _check(state.get("status") == "recorded" and type(state.get("exit_code")) is int and state["exit_code"] == 0,
               "Unsuccessful or incomplete launcher")
        source = directory / f"work-{state['run_id']}" / "source"
        _check(source_digest(source) == state.get("source_sha256"), "Changed source snapshot")
        if not smoke:
            _check(_digest(committed_sources(revision)) == state["source_sha256"], "Source differs from candidate commit")
        return _samples(log, state, smoke)
    except (RecursionError, OverflowError, TypeError, KeyError) as exc:
        raise ValueError("Invalid pilot evidence") from exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--smoke", action="store_true")
    args = parser.parse_args(argv)
    try:
        print(json.dumps(verify(args.evidence, args.revision, smoke=args.smoke), indent=2))
    except (ValueError, OSError) as exc:
        parser.exit(1, f"Unverified paper exercise. {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
