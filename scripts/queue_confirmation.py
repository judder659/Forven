"""Offline Phase 5E timing reference. No Forven imports, settings writes or service calls.

A frozen seed defines the new synthetic queues. The separate integration test
runs the actual creation and headless claim paths and checks each timestamp.
"""

from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import math
from pathlib import Path
import secrets

DAILY = 12
TICK = 1800
POLL = 5
HOST_SLOTS = 3
ATTEMPT_COST = 2000  # synthetic micro-USD, even for failed and duplicate work
MINIMUM_GAIN = 10
MIN_VALID = 10
MAX_COST = 2500
MAX_DELAY = 100
# Two independently generated queues per stratum. One leg starts each pair.
STRATA = {"short": (300, 720), "mixed": (480, 1320), "long": (1080, 1680)}
ROOT = Path(__file__).resolve().parents[1] / "docs" / "agent-research" / "phase-5-settings"


def digest(item: object) -> str:
    return hashlib.sha256(json.dumps(item, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def generate(seed: str) -> dict:
    if len(seed) != 64 or bytes.fromhex(seed).hex() != seed:
        raise ValueError("A 32-byte hexadecimal seed is required.")
    rows = []
    for name, (low, high) in STRATA.items():
        for first in (2, 4):
            key = f"{name}-{first}"
            seconds = [low + int(digest([seed, key, i]), 16) % (high - low) for i in range(DAILY)]
            rows.append({"id": key, "first": first, "seconds": seconds})
    if len({tuple(row["seconds"]) for row in rows}) != len(rows):
        raise ValueError("Repeated workloads are inadmissible.")
    return {
        "name": "phase-5e-balanced-v1", "seed": seed, "queues": rows,
        "reference_sha256": hashlib.sha256(Path(__file__).read_text(encoding="utf-8").encode()).hexdigest(),
        "admission_seconds": TICK, "poll_seconds": POLL, "host_slots": HOST_SLOTS, "developer_identities": 1,
        "outside_share_pct": 0, "daily_tasks": DAILY, "attempt_microusd": ATTEMPT_COST,
        "limits": {"min_gain_pct_each": MINIMUM_GAIN, "min_valid_per_arm": MIN_VALID,
                   "max_cost_per_valid_microusd": MAX_COST, "max_scan_p95_ms": MAX_DELAY,
                   "max_duplicates": 0, "max_failures": 0},
    }


def read_plan(path: Path, expected: str) -> dict:
    plan = json.loads(path.read_bytes())
    if digest(plan) != expected or digest(generate(plan["seed"])) != expected:
        raise ValueError("Inputs or timing reference changed after freeze.")
    return plan


def _ceil(value: int, step: int) -> int:
    return step * ((value + step - 1) // step)


def reference(row: dict, limit: int, *, fault: str | None = None) -> dict:
    """FIFO recurrence independent of the app's tick loop. Completions precede tied admissions."""
    if limit not in (2, 4) or fault not in {None, "missing", "failure", "duplicate", "scan"}:
        raise ValueError("Unsupported comparison.")
    admitted, started, finished = [], [], []
    evidence: set[int] = set()
    failed = duplicates = missing = rejections = 0
    for i, seconds in enumerate(row["seconds"]):
        release = finished[i - limit] if i >= limit else 0
        admitted.append(_ceil(release, TICK))
        started.append(_ceil(max(admitted[-1], finished[-1] if finished else 0), POLL))
        finished.append(started[-1] + seconds)
        # Every fourth reply is a valid rejection. The final reply is short
        # of the evidence floor. Keep failed and duplicate costs in the total.
        identity = 0 if fault == "duplicate" and i == 5 else i
        if i == DAILY - 1 or (fault == "missing" and i in (1, 2)):
            missing += 1
        elif fault == "failure" and i == 3:
            failed += 1
        elif identity in evidence:
            duplicates += 1
        else:
            evidence.add(identity)
            rejections += int(identity % 4 == 0)
    valid = len(evidence)
    if len(started) != DAILY or finished[-1] >= 86400 or not valid:
        raise ValueError("The queue or observation period changed.")
    # Modeled writer contention only. A scan arrives every five minutes.
    writer_ms = 120 if fault == "scan" else 20
    claims = Counter(started)
    delays = sorted(claims[t] * writer_ms for t in range(0, finished[-1], 300))
    return {
        "admitted_s": admitted, "claimed_s": started, "elapsed_s": finished[-1],
        "max_wait_s": max(s - a for s, a in zip(started, admitted, strict=True)),
        "attempts": DAILY, "valid": valid, "valid_rejections": rejections,
        "failed": failed, "duplicates": duplicates, "missing": missing,
        "cost_microusd": DAILY * ATTEMPT_COST, "cost_per_valid_microusd": math.ceil(DAILY * ATTEMPT_COST / valid),
        "scan_p95_ms": delays[math.ceil(.95 * len(delays)) - 1],
    }


def classify(pairs: list[dict]) -> str:
    """Averages cannot compensate for a missed queue or a violated cost ceiling."""
    if not pairs or any(min(p[arm]["valid"] for arm in ("two", "four")) < MIN_VALID for p in pairs):
        return "insufficient_evidence"
    for p in pairs:
        a, b = p["two"], p["four"]
        if any(r["failed"] or r["duplicates"] or r["cost_per_valid_microusd"] > MAX_COST
               or r["scan_p95_ms"] > MAX_DELAY for r in (a, b)):
            return "workload_limit"
    if any(not _meets_target(p) for p in pairs):
        return "gain_below_minimum"
    return "eligible_for_review"


def _meets_target(pair: dict) -> bool:
    a, b = pair["two"], pair["four"]
    return 100 * b["valid"] * a["elapsed_s"] >= (100 + MINIMUM_GAIN) * a["valid"] * b["elapsed_s"]


def _gain(a: dict, b: dict) -> float:
    return 100 * (b["valid"] * a["elapsed_s"] / (a["valid"] * b["elapsed_s"]) - 1)


def _pooled(pairs: list[dict], arm: str) -> dict:
    totals = {k: sum(p[arm][k] for p in pairs) for k in (
        "attempts", "valid", "valid_rejections", "failed", "duplicates", "missing", "cost_microusd", "elapsed_s",
    )}
    return {
        **totals,
        "cost_per_valid_microusd": math.ceil(totals["cost_microusd"] / totals["valid"]),
        "valid_per_hour": round(3600 * totals["valid"] / totals["elapsed_s"], 4),
        "worst_scan_p95_ms": max(p[arm]["scan_p95_ms"] for p in pairs),
        "max_wait_s": max(p[arm]["max_wait_s"] for p in pairs),
    }


def report(plan: dict) -> dict:
    if digest(plan) != digest(generate(plan["seed"])):
        raise ValueError("Incomplete or changed plan.")
    pairs = []
    for row in plan["queues"]:
        a, b = reference(row, 2), reference(row, 4)
        pairs.append({"id": row["id"], "two": a, "four": b, "gain_pct": round(_gain(a, b), 4)})
    a, b = _pooled(pairs, "two"), _pooled(pairs, "four")
    sensitivity = []
    for i in range(len(pairs)):
        subset = pairs[:i] + pairs[i + 1:]
        sensitivity.append(round(_gain(_pooled(subset, "two"), _pooled(subset, "four")), 4))
    return {
        "plan_sha256": digest(plan), "kind": "synthetic timing reference", "applied": False,
        "decision": classify(pairs), "two": a, "four": b, "gain_pct": round(_gain(a, b), 4),
        "queues_meeting_target": sum(_meets_target(p) for p in pairs),
        "omit_one_queue_gain_pct": sensitivity, "pairs": pairs,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True, dest="command")
    freeze = commands.add_parser("freeze")
    freeze.add_argument("directory", type=Path)
    for command in ("calculate", "verify"):
        check = commands.add_parser(command)
        check.add_argument("directory", type=Path)
        check.add_argument("--expected", required=True)
    args = parser.parse_args()
    path = args.directory / "plan.json"
    results = args.directory / "reference.json"
    if args.command == "freeze":
        plan = generate(secrets.token_hex(32))
        args.directory.mkdir(exist_ok=False)
        path.write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
        print(digest(plan))
    else:
        measured = report(read_plan(path, args.expected))
        if args.command == "calculate":
            with results.open("x", encoding="utf-8") as out:
                out.write(json.dumps(measured, indent=2) + "\n")
        elif digest(json.loads(results.read_bytes())) != digest(measured):
            raise ValueError("Reference does not reproduce.")
        print(measured["decision"], digest(measured))


if __name__ == "__main__":
    main()
