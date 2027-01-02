"""Frozen input tapes and virtual time for the offline creation scheduler study.

Only admissions and claims come from the app. Service time, provider replies,
per-attempt spend and the shared writer's effect on scans are synthetic.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Callable

from forven.research_missions.models import Blocked

ORDER = (("primary", "baseline_first"), ("primary", "variant_first"),
         ("confirmation", "baseline_first"), ("confirmation", "variant_first"))
# Independent FIFO queues, fixed before the first pair. Minutes of service per reply.
_TIMES = (
    (8, 12, 23, 9, 16, 10, 13, 18, 22, 11, 19, 15),
    (18, 10, 15, 17, 11, 8, 26, 12, 24, 19, 13, 10),
    (23, 16, 19, 9, 28, 14, 12, 20, 16, 18, 13, 27),
    (15, 28, 11, 19, 16, 22, 23, 8, 14, 25, 13, 21),
)
DAILY = 12
HOST_SLOTS = 4
# process_agent_tasks_once skips active identities and takes at most one
# claim per eligible identity. All creation work belongs to the same one.
WORKER_POLICY = {
    "mode": "headless", "identities": 1, "max_running_per_identity": 1,
    "execution_slots": 1, "dispatch": "tick_or_completion", "order": "fifo",
}
TICK_MIN = 15
SCAN_MIN = 5
SPEND_CAP = 24_000
MIN_VALID = 10
MIN_GAIN_PCT = 10
LIMITS = {"max_cost_per_valid_microusd": 2500, "max_failures": 0,
          "max_duplicates": 0, "max_scan_p95_ms": 100}


def workload(index: int) -> dict:
    """The ordinal binds one model response to the same job on both sides."""
    scenario, order = ORDER[index]
    return {
        "scenario": scenario, "leg": order, "writer_ms_per_claim": (20, 22, 24, 23)[index],
        "queue": [
            {"id": f"tape-{index}-{n}", "minutes": minutes, "cost_microusd": 2000,
             "reply": "contradicted" if n % 3 == 0 else "supported",
             "paired_observations": 6 if n == index else 20}
            for n, minutes in enumerate(_TIMES[index])
        ],
    }


def replay(
    tape: dict, limit: int, dispatch: Callable[[int, int | None], tuple[int, int]] | None = None,
) -> dict:
    """Refill on scheduler ticks. Dispatch a waiting idea as soon as the sole identity is idle."""
    queue = tape["queue"]
    admitted = spend = 0
    end = None
    batches: list[int] = []
    starts: list[int] = []
    for minute in range(24 * 60):
        tick = minute % TICK_MIN == 0
        if not tick and minute != end:
            continue
        finished = None
        if minute == end:
            finished = len(starts) - 1
            end = None
        waiting = admitted - len(starts)
        in_flight = waiting + int(end is not None)
        expected = min(limit - in_flight, len(queue) - admitted) if tick else 0
        eligible = int(end is None and waiting + expected > 0)
        observed = (expected, eligible) if dispatch is None else dispatch(minute, finished)
        if observed != (expected, eligible) or any(type(n) is not int for n in observed):
            raise Blocked("implementation_defect", "The queue did not honor the declared admission or claim capacity.")
        added, claimed = observed
        if tick:
            batches.append(added)
        admitted += added
        if claimed:
            job = queue[len(starts)]
            starts.append(minute)
            end = minute + job["minutes"]
            spend += job["cost_microusd"]
        if admitted > DAILY or spend > SPEND_CAP:
            raise Blocked("implementation_defect", "The replay exceeded its fixed daily budget.")
        if len(starts) == len(queue) and end is None:
            return _metrics(tape, limit, batches, starts)
    raise Blocked("implementation_defect", "The replay did not drain within the declared day.")


def _metrics(tape: dict, limit: int, batches: list[int], starts: list[int]) -> dict:
    """Measure occupancy after dispatch and scanner waits at coincident claim times."""
    arrivals = [tick * TICK_MIN for tick, n in enumerate(batches) for _ in range(n)]
    ends = [start + job["minutes"] for start, job in zip(starts, tape["queue"], strict=True)]
    elapsed = max(ends)

    def peak(begin: list[int], end: list[int]) -> int:
        return max(sum(a <= t < b for a, b in zip(begin, end, strict=True)) for t in begin)

    failures = duplicates = rejected = 0
    valid: set[str] = set()
    seen: set[str] = set()
    for job in tape["queue"]:
        key = job["id"]
        duplicates += int(key in seen)
        seen.add(key)
        if job["reply"] not in {"supported", "contradicted", "inconclusive"}:
            failures += 1
        elif job["reply"] != "inconclusive" and job["paired_observations"] >= 10 and key not in valid:
            valid.add(key)
            rejected += int(job["reply"] == "contradicted")

    spend = sum(job["cost_microusd"] for job in tape["queue"])
    writes = Counter(starts)
    delays = sorted(writes[m] * tape["writer_ms_per_claim"] for m in range(0, elapsed, SCAN_MIN))
    return {
        "effective_limit": limit, "peak_in_flight": peak(arrivals, ends), "admissions": batches,
        "peak_running": peak(starts, ends), "peak_queued": peak(arrivals, starts),
        "claims": len(starts), "claim_minutes": starts,
        "max_queue_wait_min": max(t - a for t, a in zip(starts, arrivals, strict=True)),
        "attempts": len(arrivals), "valid": len(valid), "valid_rejections": rejected,
        "failures": failures, "duplicates": duplicates, "elapsed_min": elapsed,
        "valid_per_hour": round(60 * len(valid) / elapsed, 6),
        "cost_microusd": spend,
        "cost_per_valid_microusd": math.ceil(spend / len(valid)) if valid else None,
        "scans": len(delays), "scan_p95_ms": delays[math.ceil(.95 * len(delays)) - 1],
    }


def _gain(baseline: dict, variant: dict) -> float | None:
    if not baseline["valid"] or not variant["valid"]:
        return None
    ratio = variant["valid"] * baseline["elapsed_min"] / (baseline["valid"] * variant["elapsed_min"])
    return round((ratio - 1) * 100, 6)


def _pool(legs: list[dict]) -> dict:
    # Each repeat has a disjoint queue. Sum counts and time rather than averaging rates.
    totals = {key: sum(leg[key] for leg in legs) for key in (
        "attempts", "claims", "valid", "valid_rejections", "failures", "duplicates", "cost_microusd", "elapsed_min",
    )}
    valid = totals["valid"]
    cost_known = valid and all(leg["cost_per_valid_microusd"] is not None for leg in legs)
    scans = [leg["scan_p95_ms"] for leg in legs]
    return {
        **totals, "effective_limit": legs[0]["effective_limit"],
        **{key: max(leg[key] for leg in legs)
           for key in ("peak_in_flight", "peak_running", "peak_queued", "max_queue_wait_min")},
        "valid_per_hour": round(valid * 60 / totals["elapsed_min"], 6) if valid else None,
        "cost_per_valid_microusd": math.ceil(totals["cost_microusd"] / valid) if cost_known else None,
        "scan_p95_ms": max(scans) if None not in scans else None,
    }


def classify(pairs: list[dict]) -> dict:
    """Judge every repeat separately. Pooled rates are descriptive and cannot waive a miss."""
    if [(row["scenario"], row["leg"]) for row in pairs] != list(ORDER):
        raise Blocked("preview_unknown", "All four matched settings replays are required.")
    sides = [row[key] for row in pairs for key in ("baseline", "variant")]
    if any(row["baseline"]["effective_limit"] != 2 or row["variant"]["effective_limit"] != 4
           or row["restored_limit"] != 2 for row in pairs):
        raise Blocked("implementation_defect", "The effective change or rollback could not be verified.")

    diagnostics = []
    results = {}

    def add(code: str, status: str, message: str, **measurement: object) -> None:
        diagnostics.append({"code": code, "required": True, "status": status, "message": message, **measurement})

    sample = min(leg["valid"] for leg in sides)
    enough = sample >= MIN_VALID
    add("matched_pairs", "pass" if enough else "unavailable",
        "Smallest number of distinct valid investigations per side across the four matched pairs.",
        value=sample, threshold=MIN_VALID, unit="investigations")
    exercised = all(row["variant"]["peak_in_flight"] > row["baseline"]["peak_in_flight"] for row in pairs)
    add("effective_settings", "pass" if exercised else "unavailable",
        "Each worker read back the expected setting. " + (
            "Every trial admitted more queued and running ideas combined." if exercised
            else "Some trials did not use the extra admission capacity."
        ))
    missed_gain = False
    for scenario, code in (("primary", "throughput"), ("confirmation", "confirmation")):
        rows = [row for row in pairs if row["scenario"] == scenario]
        baseline, variant = (_pool([row[key] for row in rows]) for key in ("baseline", "variant"))
        gains = [_gain(row["baseline"], row["variant"]) for row in rows]
        results[scenario] = {"baseline": baseline, "variant": variant, "gain_pct": _gain(baseline, variant),
                             "repeat_gains_pct": gains}
        minimum = min(gains) if None not in gains else None
        measured = all(min(row["variant"]["valid"], row["baseline"]["valid"]) >= MIN_VALID
                       and row["variant"]["peak_in_flight"] > row["baseline"]["peak_in_flight"] for row in rows)
        # As with the strategy comparator, a measured negative result is valid
        # evidence. Missing the gain disproves the claim without invalidating the test.
        message = f"Smallest gain across the two {scenario} queues, run in opposite orders."
        if measured and minimum is not None:
            missed_gain |= minimum < MIN_GAIN_PCT
            message += (" The required gain was missed." if minimum < MIN_GAIN_PCT
                        else " Both repeats met the required gain.")
        add(code, "pass" if measured and minimum is not None else "unavailable", message,
            value=minimum, threshold=MIN_GAIN_PCT, unit="percent")

    for code, field, unit, label in (
        ("cost", "cost_per_valid_microusd", "microUSD", "modeled cost per valid result"),
        ("failures", "failures", "attempts", "failed attempts"),
        ("duplicates", "duplicates", "attempts", "duplicate ideas"),
        ("scan_delay", "scan_p95_ms", "ms", "95th-percentile wait before a scan starts"),
    ):
        values = [leg[field] for leg in sides]
        worst = max(values) if None not in values else None
        threshold = LIMITS[f"max_{field}"]
        status = "unavailable" if worst is None else "pass" if worst <= threshold else "concern"
        add(code, status, f"Highest {label} across all eight runs.", value=worst, threshold=threshold, unit=unit)
    add("rollback", "pass", "A fresh process verified the restored two-idea limit after every trial.")

    gains = [gain for result in results.values() for gain in result["repeat_gains_pct"]]
    if not enough or not exercised:
        conclusion = "inconclusive"
        reason = "insufficient_sample" if not enough else "capacity_unused"
        summary = ("Too few distinct valid results in at least one run." if not enough else
                   "At least one pair could not use the extra admission capacity.")
    elif any(d["status"] == "unavailable" for d in diagnostics):
        conclusion, reason = "inconclusive", "missing_evidence"
        summary = "At least one required measurement is missing."
    elif any(d["status"] == "concern" for d in diagnostics):
        conclusion, reason = "contradicted", "workload_limit"
        summary = "At least one run breached a workload limit."
    elif missed_gain:
        conclusion, reason = "contradicted", "gain_below_minimum"
        misses = sum(gain < MIN_GAIN_PCT for gain in gains)
        summary = (f"Raising the admission limit from two to four missed the required {MIN_GAIN_PCT}% gain "
                   f"on {misses} of {len(gains)} queues. Throughput changed by {min(gains):.1f}% to {max(gains):.1f}%.")
    else:
        conclusion, reason = "supported_in_scope", "gain_within_limits"
        control_wait, trial_wait = (max(row[key]["scan_p95_ms"] for row in pairs)
                                    for key in ("baseline", "variant"))
        summary = (f"Admitting up to four ideas delivered {min(gains):.1f}% to {max(gains):.1f}% more valid results per hour "
                   "until the queues emptied. The daily limit was unchanged. "
                   f"Worst 95th-percentile scan wait was {control_wait} ms with a limit of two and {trial_wait} ms "
                   f"with four ({LIMITS['max_scan_p95_ms']} ms limit).")
    return {
        **results, "diagnostics": diagnostics, "conclusion": conclusion, "reason": reason,
        "summary": f"Simulated replay. {summary} No operator setting changed.",
    }
