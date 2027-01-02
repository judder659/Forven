"""Pure, isolated sensitivity analysis over already matched paper closes."""

from __future__ import annotations

import math
from statistics import fmean

from forven.research_missions.paper_records import Series
from forven.work_budget import check_work_budget


def compound(values: list[float]) -> float:
    return math.prod(1 + x for x in values) - 1


def daily(s: Series) -> list[float]:
    return [compound([s.returns[i], s.returns[i + 1]]) for i in range(0, 14, 2)]


def underwater(values: list[float]) -> dict[int, float]:
    wealth = peak = 1.0
    draws = {}
    for i, value in enumerate(values):
        wealth *= 1 + value
        peak = max(peak, wealth)
        if wealth < peak:
            draws[i] = 1 - wealth / peak
    return draws


def _coverage(book: list[Series]) -> set[str]:
    return {f"{s.market}/{regime}" for s in book for regime in s.regimes}


def scenarios(book: list[Series], challengers: list[Series], overlaps: list[tuple[str, str]]) -> dict:
    result = {
        "kind": "isolated simulation", "available": False,
        "assumptions": "Equal daily capital per slot. Removed and reserved slots stay in cash. "
                       "Use recorded net closes without new fills or rebalancing costs.",
        "review": "Independent review and fresh evidence required before considering any removal.",
    }
    if not book or not all(s.ready for s in book):
        return {**result, "reason": "Need complete revisions, marks, costs and 14 matched half-days per member."}
    if any(s.costs != book[0].costs or s.contract.get("leverage") != book[0].contract.get("leverage")
           for s in book):
        return {**result, "reason": "Cost or leverage assumptions differ across members."}
    # Freeze the original capital budget for every comparison. Reserve a slot
    # even when no challenger is ready, so its arrival cannot resize the control.
    slots = len(book) + 1
    candidates = [s for s in challengers if s.ready and s.costs == book[0].costs
                  and s.contract.get("leverage") == book[0].contract.get("leverage")]
    paths = {s.sid: daily(s) for s in book + candidates}

    def combined(group: list[Series]) -> list[float]:
        # Reuse each sleeve's daily returns, retaining the original summation
        # order and fixed denominator even when a sleeve sits in cash.
        values = [paths[s.sid] for s in group]
        return [math.fsum(path[i] for path in values) / slots for i in range(7)]

    baseline = combined(book)
    coverage = _coverage(book)
    control = compound(baseline)

    def replay(exclude: tuple[str, ...], add: Series | None = None) -> dict:
        check_work_budget()
        retained = [s for s in book if s.sid not in exclude]
        group = retained + ([add] if add else [])
        path = combined(group)
        net = compound(path)
        leave_out = [compound(path[:i] + path[i + 1:]) - compound(baseline[:i] + baseline[i + 1:])
                     for i in range(7)]
        affected = [add] if add else [s for s in book if s.sid in exclude]
        common_losses = None
        if affected and retained:
            common_losses = sum(a < 0 and b < 0 for a, b in zip(
                combined(affected), combined(retained) if add else path, strict=True))
        remaining = _coverage(group)
        return {
            "remove": list(exclude), "add": add.sid if add else None, "net": net, "delta": net - control,
            "leave_one_day_out_delta": [min(leave_out), max(leave_out)],
            "shared_loss_days": common_losses, "max_drawdown": max(underwater(path).values(), default=0.0),
            "lost_coverage": sorted(coverage - remaining),
            "added_coverage": sorted(remaining - coverage),
        }

    rows = [replay(())] + [replay((s.sid,)) for s in book] + [replay(pair) for pair in overlaps]
    for challenger in candidates:
        rows.append(replay((), challenger))
        rows.extend(replay((s.sid,), challenger) for s in book)
    return {
        **result, "available": True, "days": 7, "slots": slots, "rows": rows,
        "standalone": {sid: {"net": compound(values), "mean_daily": fmean(values),
                             "drawdown_days": len(underwater(values))} for sid, values in paths.items()},
        "unmatched_challengers": [s.sid for s in challengers if s not in candidates],
        "alternatives": None if candidates else "No separate challenger lane has matched receipts. New paper admissions are compared separately.",
    }
