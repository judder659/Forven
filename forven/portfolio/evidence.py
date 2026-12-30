"""Read-only evidence triage and prospective research protections.

No API here runs a backtest. The original family lock and global seal are
authoritative. A proposal cannot make a previously read period unseen.
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from collections.abc import Iterable, Mapping
from typing import Any, Literal

from pydantic import Field, StrictBool

from forven.portfolio.ledger import Conflict
from forven.portfolio.models import Frozen, Key, Millis, encode, identity
from forven.portfolio.ownership import transaction


class PaperOnly(str):
    reason_code = "paper_only"


class EngineMismatch(str):
    reason_code = "engine_mismatch"


def classify(checks: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Partition by earliest broken link. Also retain independent findings."""
    indexed = {c["key"]: c for c in checks}
    execution = indexed.get("execution_verified", {})
    flags = [
        str(c.get("code") or c["key"])
        for c in indexed.values()
        if c.get("ok") is not True
    ]
    broken = execution.get("code")
    if broken in {"paper_only", "engine_mismatch"}:
        first = broken
    elif (
        execution.get("ok") is not True
        or indexed.get("engine_fresh", {}).get("ok") is not True
    ):
        first = "stale_reference"
    elif indexed.get("backtest_trades", {}).get("ok") is not True:
        first = "missing_history"
    else:
        first = "current"
    check = indexed.get("robustness", {})
    robustness = (
        "pass"
        if check.get("ok") is True
        else "fail"
        if check.get("code") == "robustness_failed"
        else "missing"
    )
    action = {
        "paper_only": "revalidate_in_gauntlet",
        "engine_mismatch": "reproduce_on_current_engine",
        "stale_reference": "verify_original_result",
        "missing_history": "restore_original_history",
        "current": {
            "pass": "inspect_remaining_gates",
            "fail": "review_measured_failure",
            "missing": "verify_robustness_evidence",
        }[robustness],
    }[first]
    return {"first": first, "flags": flags, "robustness": robustness, "action": action}


def audit(entries: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Cached entries without structured proof remain unclassified."""
    first: Counter[str] = Counter()
    overlap: Counter[str] = Counter()
    current: Counter[str] = Counter()
    for entry in entries:
        record = entry.get("evidence") or {}
        reason = record.get("first", "unclassified")
        first[reason] += 1
        overlap.update(set(record.get("flags", ())))
        if reason == "current":
            current[record.get("robustness", "missing")] += 1
    return {
        "count": sum(first.values()),
        "partition": dict(first),
        "current_robustness": dict(current),
        "overlapping": dict(overlap),
    }


class Seal(Frozen):
    """The earliest globally protected timestamp wins, across all readers."""

    cohort: Key
    family: Key
    binding: Key
    declared_ms: Millis
    first_read_ms: Millis
    start_ms: Millis
    end_ms: Millis
    global_start_ms: Millis
    protected_since_ms: Millis
    known_clean: StrictBool
    exposures: tuple[
        Literal[
            "cache",
            "feature",
            "export",
            "dataset",
            "agent",
            "selection",
            "restore",
            "warmup",
        ],
        ...,
    ] = ()
    family_budget: int = Field(default=3, strict=True, ge=1, le=1000)

    @property
    def problems(self) -> tuple[str, ...]:
        issues = []
        if not self.known_clean or self.exposures:
            issues.append("contaminated_research")
        if (
            self.declared_ms >= self.first_read_ms
            or self.protected_since_ms > self.declared_ms
        ):
            issues.append("retrospective_design")
        if self.start_ms != self.global_start_ms or self.end_ms <= self.start_ms:
            issues.append("global_seal_required")
        return tuple(issues)

    @property
    def family_key(self) -> str:
        return identity(self.family, self.start_ms)


def record_design(conn: sqlite3.Connection, seal: Seal) -> str:
    """Register metadata alone. Never creates an additional evaluation allowance."""
    transaction(conn)
    if seal.problems:
        raise Conflict(seal.problems[0])
    previous = conn.execute(
        "SELECT design FROM pool_seals WHERE binding=?", (seal.binding,)
    ).fetchone()
    if previous and previous[0] != encode(seal):
        raise Conflict("research_design_frozen")
    if not previous:
        conn.execute(
            "INSERT INTO pool_seals(binding,family,design) VALUES(?,?,?)",
            (seal.binding, seal.family_key, encode(seal)),
        )
    return identity(seal)


def holdout_action(
    state: Mapping[str, Any],
    *,
    prerequisites: bool,
    fit: str,
    authorized: bool,
    seal: Seal | None,
) -> str:
    """Only a request for the existing, locked workflow can result from this check.

    Even a successful recorded result cannot override a broken seal. Treat
    exemptions, unreadable evidence and incomplete prior attempts as holds.
    """
    if not seal or seal.problems:
        return "verify_seal"
    status = state.get("state")
    if status in ("pass", "fail") and state.get("result_id"):
        return "reuse_pass" if status == "pass" else "retain_failure"
    if status == "running":
        return "wait"
    if status != "missing" or state.get("result_id") or state.get("attempts"):
        return "review_original"
    if not prerequisites or fit not in ("trial", "normal_only"):
        return "prerequisites"
    if not authorized:
        return "approval_required"
    return "request_locked_workflow"
