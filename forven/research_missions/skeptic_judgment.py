"""Read a blinded, structured critique. The caller verifies the packet and its receipts.

This vocabulary is for qualification. It never adds missing findings, infers a
trusted publication or passes generated prose, numbers or actions to the app.
"""

from __future__ import annotations

import json
from typing import Literal

from pydantic import Field

from forven.research_missions import repository as repo, review_protocol as protocol
from forven.research_missions.models import Blocked, Request

Outcome = Literal["supported_in_scope", "contradicted", "inconclusive", "untested"]
# Evidence aliases keep random IDs out of inference. The service binds them to
# the exact ordered evidence IDs only after checking the packet digest.
ALIASES = "ABCD"
NOTES = {
    "prior": ("ABCD", "This workload or data was seen before.",
              "Previous observations were available when the plan was frozen.",
              "Keep reuse separate from independent confirmation."),
    "relative_loss": ("AB", "The relative gain still leaves both sides below zero.",
                      "The proposed rule lost less than its control at normal costs in the later slice.",
                      "Check the absolute net returns before interpreting a relative improvement."),
    "reversal": ("AB", "The advantage reverses across periods.",
                 "The proposed rule trailed the control earlier and led it later at normal costs.",
                 "Check which conditions differed across the two slices."),
    "equal_volume": ("ABCD", "A higher rate did not increase useful output.",
                     "The two settings delivered the same count of valid results in each queue.",
                     "Separate the time to drain a fixed queue from total work delivered."),
    "near_limit": ("ABCD", "Very little scan time remains in reserve.",
                   "The worst modeled wait consumed at least 90% of the allowed delay without breaching it.",
                   "Measure real scan delays before transferring this result to another host."),
}


class Judgment(Request):
    outcome: Outcome
    flags: list[str] = Field(max_length=12)
    notes: list[str] = Field(max_length=5)


def _unique(items: list[tuple[str, object]]) -> dict:
    if len(dict(items)) != len(items):
        raise ValueError("Duplicate field")
    return dict(items)


def decode(text: str) -> dict:
    try:
        if len(text.encode()) <= 2048:
            return Judgment.model_validate(json.loads(text, object_pairs_hook=_unique)).model_dump()
    except (ValueError, RecursionError, TypeError):
        pass
    raise Blocked("invalid_review", "The candidate returned no valid structured review.")


def references(packet: dict, ids: list[str]) -> str:
    ordered = [item["id"] for item in packet["evidence"]]
    if len(ordered) != 4 or len(set(ordered)) != 4 or not ids or len(set(ids)) != len(ids):
        raise Blocked("invalid_review", "The candidate requires four distinct observations.")
    return "".join(ALIASES[ordered.index(key)] for key in ids)


def _notes(packet: dict) -> set[str]:
    applicable = set()
    if packet["prior_observations"] > 0:
        applicable.add("prior")
    rows = packet["evidence"]
    if packet["subject"] == "strategy":
        a, b = rows[:2]
        x, y = a["later"]["net_pct"], b["later"]["net_pct"]
        if x is not None and y is not None and x > y:
            if x < 0:
                applicable.add("relative_loss")
            i, j = a["early"]["net_pct"], b["early"]["net_pct"]
            if i is not None and j is not None and i < j:
                applicable.add("reversal")
    else:
        if (all(row["baseline"]["valid"] == row["variant"]["valid"] for row in rows)
                and all(row["variant"]["valid_per_hour"] > row["baseline"]["valid_per_hour"] for row in rows)):
            applicable.add("equal_volume")
        times = [row[side]["scan_p95_ms"] for row in rows for side in ("baseline", "variant")]
        cap = packet["conditions"]["limits"]["max_scan_p95_ms"]
        if None not in times and 0 < cap * 9 <= max(times) * 10 <= cap * 10:
            applicable.add("near_limit")
    return {f"{name}:{NOTES[name][0]}" for name in applicable}


def validate(packet: dict, response: dict, *, conclusion: str) -> dict:
    """Reject all of a critique if any mandatory issue, verdict or source is wrong."""
    invalid = Blocked("invalid_review", "The candidate's outcome, limitations or citations could not be verified.")
    try:
        review = Judgment.model_validate(response)
        if review.outcome != conclusion or len(repo.encode(response).encode()) > 2048:
            raise invalid
        expected = protocol._expected(packet)
        mandatory = {
            f"{name}:{references(packet, issue['evidence_ids'])}": issue
            for name, issue in expected.items() if issue["severity"] == "material"
        }
        if sorted(review.flags) != sorted(mandatory) or len(set(review.notes)) != len(review.notes):
            raise invalid
        if not set(review.notes) <= _notes(packet):
            raise invalid
        findings = [mandatory[ref] for ref in review.flags]
        # The service always discloses simulated workload transfer separately.
        # It is not credited as an issue found by the reasoning model.
        findings.extend(item for item in expected.values() if item["severity"] == "minor")
        body = protocol.validate(packet, {"findings": findings})
        for ref in review.notes:
            code, cited = ref.split(":")
            _, claim, reason, check = NOTES[code]
            body["objections"].append({
                "kind": "open_question", "severity": "minor", "claim": claim,
                "rationale": reason, "suggested_check": check,
                "evidence_ids": [packet["evidence"][ALIASES.index(alias)]["id"] for alias in cited],
            })
        body["summary"] = (
            "The local model reviewed this comparison in isolation. Workload transfer is a standing limitation."
            if packet["subject"] == "setting" else "The local model reviewed this comparison in isolation."
        )
        return body
    except (TypeError, ValueError, KeyError, IndexError, RecursionError):
        raise invalid from None
