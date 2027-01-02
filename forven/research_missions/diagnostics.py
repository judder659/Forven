"""Replayable checks over permitted receipts. A disappointing outcome is not a defect."""

from __future__ import annotations

from typing import Literal

from pydantic import ConfigDict, Field

from forven.research_missions.models import Blocked, Request

VERSION = 2


class Diagnostic(Request):
    model_config = ConfigDict(allow_inf_nan=False)

    code: str = Field(pattern="^[a-z_]{1,48}$")
    status: Literal["pass", "defect", "concern", "unavailable", "not_applicable"]
    message: str = Field(min_length=1, max_length=500)
    required: bool = True
    value: float | int | None = None
    threshold: float | int | None = None
    unit: str | None = None
    evidence_ids: list[str] = Field(min_length=1, max_length=4)


def _concentration(previews: list[dict], ids: list[str], delta: float | None) -> Diagnostic:
    fields = {"code": "concentration", "evidence_ids": ids, "unit": "percentage points", "threshold": 0}
    if delta is None or delta <= 0:
        return Diagnostic(**fields, status="not_applicable", required=False,
                          message="No measured positive edge to attribute to a single week.")
    a, b = (receipt["facts"]["exit_week_pp"] for receipt in previews[:2])
    contributions = {k: a.get(k, 0.0) - b.get(k, 0.0) for k in sorted(a.keys() | b.keys())}
    if not contributions:
        return Diagnostic(**fields, status="unavailable", message="Weekly attribution is missing.")
    week = max(contributions, key=contributions.get)
    residual = round(sum(contributions.values()) - contributions[week], 6)
    return Diagnostic(**fields, value=residual, status="concern" if residual <= 0 else "pass",
                      message=(f"Net difference excluding the UTC week of {week} "
                               f"({contributions[week]:+.3f} points). Includes exits and terminal valuations "
                               "at fixed capital, without retrading."))


def _strategy(plan: dict, report: dict, ids: list[str]) -> list[Diagnostic]:
    previews = report["previews"]
    primary = ids[:2]
    a, b, stressed_a, stressed_b = [r["later"] for r in previews]
    n = min(a["trades"], b["trades"])
    floor = plan["minimum_trades"]
    affected = [p["facts"]["first_affected_bar"] for p in previews if p["facts"]["first_affected_bar"]]
    trials = len({p["leg"] for p in previews})
    delta = report["difference_pp"]
    difference = None
    unchanged = plan["fee_bps"] == plan["slippage_bps"] == 0
    if not unchanged and stressed_a["net_pct"] is not None and stressed_b["net_pct"] is not None:
        difference = round(stressed_a["net_pct"] - stressed_b["net_pct"], 6)
    collapse = difference is not None and delta is not None and delta > 0 >= difference
    return [
        Diagnostic(code="pairing", status="pass", evidence_ids=ids,
                   message="Both rules used the same bars, dates, costs and exit settings."),
        Diagnostic(code="timing", status="defect" if affected else "pass", evidence_ids=ids,
                   message=(f"First signal or entry timing mismatch at {min(affected)}." if affected else
                            "Three prefixes and their per-bar decisions matched. Signals in both periods and all "
                            "next-open entries matched the rules reconstructed from completed bars.")),
        Diagnostic(code="breadth", status="pass" if trials == plan["declaration"]["trial_limit"] else "defect",
                   evidence_ids=ids, value=trials, threshold=plan["declaration"]["trial_limit"], unit="rules",
                   message=(f"Four receipts cover the rules and their cost stress. "
                            f"{len(plan['prior_evidence_ids'])} prior measurements were visible at declaration.")),
        Diagnostic(code="sample", status="pass" if n >= floor else "unavailable", evidence_ids=primary,
                   message=(f"Smaller later sample at normal costs. Filtered had {a['trades']} closes and "
                            f"{a['marked_open']} marked open. Control had {b['trades']} closes and "
                            f"{b['marked_open']} marked open. Only closes count toward the minimum."),
                   unit="closed trades", threshold=floor, value=n),
        Diagnostic(code="comparator", status="unavailable" if delta is None else "pass", evidence_ids=primary,
                   value=delta, threshold=0, unit="percentage points",
                   message="Filtered minus control at normal costs. Zero or less contradicts the claim with enough trades."),
        Diagnostic(code="cost_stress", evidence_ids=ids, value=difference, threshold=0, unit="percentage points",
                   status="unavailable" if difference is None else "concern" if collapse else "pass",
                   message=("Both declared costs are zero. Doubling them cannot test cost sensitivity." if unchanged else
                            "The positive difference disappears at doubled fees and slippage." if collapse else
                            "Difference at doubled fees and slippage, with funding unchanged.")),
        _concentration(previews, primary, delta),
    ]


def evaluate(plan: dict, report: dict, ids: list[str]) -> list[dict]:
    """Use only after independently verifying both the ordered receipts and derived report."""
    if len(ids) != 4 or len(set(ids)) != 4:
        raise Blocked("missing_evidence", "The declared observations are incomplete.")
    if plan["declaration"]["subject"] == "setting":
        rows = [
            Diagnostic(**item, evidence_ids={"throughput": ids[:2], "confirmation": ids[2:]}.get(item["code"], ids))
            for item in report["diagnostics"]
        ]
    else:
        rows = _strategy(plan, report, ids)
    if sorted(row.code for row in rows) != sorted(plan["declaration"]["diagnostics"]):
        raise Blocked("missing_diagnostic", "The required checks do not match the original declaration.")
    return [row.model_dump() for row in rows]
