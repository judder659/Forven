"""Check one uninterrupted 24-hour release_soak.py log against its source revision.

Exit 0 for complete evidence, 2 for a valid partial run and 1 for invalid evidence.
Review the reported memory and latency measurements separately.
"""

import argparse
import json
import math
import re
import statistics
import time
from pathlib import Path
from typing import Any

# All 23 closed SMA trades, including the recorded entry cost. Independent of the first sample.
EXPECTED_DIGEST = "8c5cb9e89893d3e5256e20bcb69f16429e309819f171eae65fa03a1914833c93"
DURATION = 86400
INTERVAL = 30


def _number(row: dict[str, Any], name: str) -> float:
    value = row.get(name)
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError(f"Invalid {name}")
    return value


def _record(line: str) -> dict[str, Any]:
    row = json.loads(line)
    if not isinstance(row, dict):
        raise ValueError("Expected a JSON object")
    return row


def verify(log: Path, revision: str) -> dict[str, Any]:
    if not re.fullmatch("[0-9a-f]{40}", revision):
        raise ValueError("Supply the full source commit SHA")
    memory: list[int] = []
    queries: list[float] = []
    elapsed = max_gap = last_restore = 0.0
    restores = 0
    complete = False
    with log.open(encoding="utf-8") as stream:
        header = _record(stream.readline())
        if header.get("revision") != revision or header.get("dirty") is not False:
            raise ValueError("Expected a clean checkout at the requested revision")
        if header.get("seconds") != DURATION or header.get("interval") != INTERVAL:
            raise ValueError("Expected a 24-hour run with a 30-second interval")
        last_wall = start = _number(header, "start")
        max_wall_gap = 0.0
        for cycle, line in enumerate(stream, 1):
            row = _record(line)
            if complete or type(row.get("cycle")) is not int or row["cycle"] != cycle:
                raise ValueError(f"Unexpected record at cycle {cycle}")
            if row.get("digest") != EXPECTED_DIGEST or row.get("trades") != 23:
                raise ValueError(f"Unexpected simulation result at cycle {cycle}")
            current = _number(row, "elapsed_s")
            gap = current - elapsed
            # On Linux, monotonic time may pause during suspend. Check the
            # actual observation times as well as the runner's elapsed clock.
            wall = _number(row, "wall_time")
            wall_gap = wall - last_wall
            if wall_gap <= 0 or wall_gap > 2 * INTERVAL:
                raise ValueError(f"Invalid wall clock interval at cycle {cycle}")
            max_wall_gap = max(max_wall_gap, wall_gap)
            last_wall = wall
            if gap > 2 * INTERVAL or (cycle > 1 and (gap <= 0 or (gap < INTERVAL and current < DURATION))):
                raise ValueError(f"Invalid sampling interval at cycle {cycle}")
            max_gap = max(max_gap, gap)
            elapsed = current
            complete = elapsed >= DURATION
            if row.get("finished") is not complete:
                raise ValueError(f"Invalid completion marker at cycle {cycle}")
            if type(row.get("restored")) is not bool:
                raise ValueError(f"Missing restore status at cycle {cycle}")
            # The runner requests the next backup ten minutes after the last.
            # Allow for cycle duration and rounding of reported timestamps.
            if row["restored"]:
                last_restore = elapsed
                restores += 1
            elif cycle == 1 or complete or elapsed - last_restore > 600:
                raise ValueError(f"Missing restore at cycle {cycle}")
            if type(row.get("rss_bytes")) is not int or row["rss_bytes"] <= 0:
                raise ValueError(f"Invalid memory sample at cycle {cycle}")
            memory.append(row["rss_bytes"])
            queries.append(_number(row, "filter_ms"))
    if not queries:
        raise ValueError("No completed cycles")
    if complete and last_wall - start < DURATION:
        raise ValueError("Wall clock coverage is under 24 hours")
    return {
        "last_sample": last_wall, "max_wall_gap_s": round(max_wall_gap, 2),
        "revision": revision, "start": start, "complete": complete, "cycles": len(queries),
        "elapsed_s": elapsed, "max_gap_s": round(max_gap, 2), "restores": restores,
        "rss_start": memory[0], "rss_last": memory[-1], "rss_peak": max(memory),
        "median_ms": round(statistics.median(queries), 2),
        "p95_ms": sorted(queries)[math.ceil(0.95 * len(queries)) - 1],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=Path)
    parser.add_argument("--revision", required=True)
    args = parser.parse_args()
    try:
        result = verify(args.log, args.revision)
    except (ValueError, OverflowError, OSError) as error:
        parser.exit(1, f"Invalid stability evidence: {error}\n")
    if not result["complete"]:
        age = time.time() - result["last_sample"]
        result["sample_age_s"] = round(age, 2)
        result["stale"] = not 0 <= age <= 2 * INTERVAL
    print(json.dumps(result, sort_keys=True))
    return 0 if result["complete"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
