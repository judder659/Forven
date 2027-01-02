"""Read-only coordination rehearsal. An observation never authorizes a follow-up."""

from __future__ import annotations

from datetime import datetime
import sqlite3

from forven.research_missions import budgets, ledger, policy, shadow_signals
from forven.research_missions.models import Blocked, OPERATOR, TERMINAL


# Only these sentences may cross the receipt boundary. Never interpolate an
# event, mission, provider message, evidence reference or operator comment.
_DECISIONS = {
    **shadow_signals.DECISIONS,
    "unknown": ("hold", "The original event could not be confirmed."),
    "older": ("superseded", "A newer revision replaced this event."),
    "duplicate": ("superseded", "The same completion was already recorded."),
    "elapsed": ("hold", "The deadline elapsed. Check the current record."),
    "usage": ("hold", "Reconcile outstanding or disputed usage before further work."),
    "unverified": ("hold", "The recorded comparison is incomplete. Check the original receipts."),
    "complete": ("stop", "The comparison ended. A distinct question requires separate authorization."),
    "ended": ("stop", "The mission ended. No follow-up was requested."),
    "acknowledged": ("observe", "The worker acknowledged the existing stop."),
    "blocked": ("hold", "The mission is blocked. Check its recorded reason before resuming."),
    "paused": ("hold", "The operator paused this mission."),
    "operator": ("observe", "The operator decision is recorded. Its scope stays unchanged."),
    "waiting": ("hold", "The mission is waiting for an operator decision."),
    "review": ("hold", "Review observations cannot authorize publication or further work."),
    "objection": ("hold", "The review still has unresolved issues. Check the original objections."),
    "progress": ("observe", "The existing worker owns this step."),
    "receipt": ("observe", "The usage record changed. No new request was made."),
    "observation": ("observe", "A paper week was saved. Check current evidence before relying on it."),
    "revised": ("hold", "This paper window has competing records. Recheck the current inputs."),
    "open": ("hold", "A paper proposal needs a fresh evidence check and an operator decision."),
    "dismissed": ("stop", "The operator dismissed this proposal."),
    "drafted": ("observe", "The proposal has a linked draft. Starting work requires a separate decision."),
}
REASONS = frozenset(reason for _, reason in _DECISIONS.values())
_COUNTS = ("spent_microusd", "reserved_microusd", "evidence_count", "unresolved_count")


def valid_decision(value: object) -> bool:
    """Reject unrecognized or expanded receipts, including after a restore."""
    return (isinstance(value, dict) and set(value) == {"action", "reason", *_COUNTS}
            and (value["action"], value["reason"]) in _DECISIONS.values()
            and all(value[k] is None or type(value[k]) is int and 0 <= value[k] <= 2**53 - 1 for k in _COUNTS))


def _decision(code: str, **counts: int | None) -> dict:
    action, reason = _DECISIONS[code]
    return {"action": action, "reason": reason, **{name: counts.get(name) for name in _COUNTS}}


def _expired(deadline: str) -> bool:
    try:
        return datetime.fromisoformat(deadline) <= datetime.fromisoformat(policy.now())
    except (TypeError, ValueError, OverflowError):
        return True


def _paper(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    key = (row["sequence"], row["source_id"], row["created_at"])
    if row["source"] == "observation":
        if row["version"] != 1 or row["mission_id"] is not None:
            return _decision("unknown")
        # Reverting a correction reuses a saved digest. Insertion order cannot
        # establish which revision currently matches the paper book.
        observation = conn.execute("""
            SELECT EXISTS(SELECT 1 FROM research_portfolio_observations b
                          WHERE b.cohort=a.cohort AND b.window_start=a.window_start
                            AND b.window_end=a.window_end AND b.id<>a.id) AS competing
            FROM research_portfolio_observations a WHERE sequence=? AND id=? AND created_at=?
        """, key).fetchone()
        if observation is None:
            return _decision("unknown")
        return _decision("revised" if observation["competing"] else "observation")

    proposal = conn.execute("""
        SELECT p.state,p.expires_at,EXISTS(SELECT 1 FROM research_proposals n
            WHERE n.id=p.id AND n.version>p.version) AS replaced
        FROM research_proposals p
        WHERE p.sequence=? AND p.id=? AND p.created_at=? AND p.version=? AND p.mission_id IS ?
    """, (*key, row["version"], row["mission_id"])).fetchone()
    if not proposal:
        return _decision("unknown")
    if proposal["replaced"]:
        return _decision("older")
    if proposal["state"] == "open" and _expired(proposal["expires_at"]):
        return _decision("elapsed")
    return _decision(proposal["state"])


def _classify(conn: sqlite3.Connection, event: sqlite3.Row) -> str:
    mission_id, action, state = event["mission_id"], event["action"], event["state"]
    if state not in TERMINAL and _expired(event["deadline"]):
        return "elapsed"
    if state in ("blocked", "paused", "failed"):
        return "paused" if state == "paused" else "blocked"
    if state == "awaiting_decision":
        return "waiting"
    if action == "complete":
        # Count only measurements from this revision. This confirms recording,
        # never current source availability, scientific merit or eligibility.
        experiment = conn.execute("""
            SELECT x.id,x.mission_id,x.scope_digest,x.plan_digest FROM research_experiments x
            WHERE x.mission_id=? AND x.revision=(SELECT MAX(revision) FROM research_experiments WHERE mission_id=?)
              AND x.state='closed' AND x.report_json IS NOT NULL AND x.consumed_at IS NOT NULL
              AND 4=(SELECT COUNT(*) FROM research_evidence e WHERE e.experiment_id=x.id
                     AND e.mission_id=x.mission_id AND e.scope_digest=x.scope_digest AND e.kind='preview'
                     AND e.missing_reason IS NULL AND e.measurement_json IS NOT NULL)
        """, (mission_id, mission_id)).fetchone()
        if state != "completed" or not experiment:
            return "unverified"
        # A restored ledger can be internally consistent but missing the
        # entire allocation. Never turn that into a free completed run.
        budgets.require_verified(conn, experiment)
        return "complete"
    if action in {"cancel", "close", "handoff", "expire", "deadline"} and state in TERMINAL:
        return "ended"
    if action == "stop_acknowledged" and state in TERMINAL:
        return "acknowledged"
    if action in {"reconcile", "usage_reserved", "usage_dispatched", "usage_released", "usage_settled",
                  "late_receipt_saved", "usage_conflict", "usage_overrun", "usage_held", "review_receipt_pending"}:
        return "receipt"
    if event["review_id"]:
        # Preserve the existing operator summary's material-objection rule.
        if conn.execute("""
            SELECT 1 FROM research_objections o WHERE o.review_id=? AND (
                (o.severity='material' AND o.kind<>'concern') OR NOT EXISTS (
                    SELECT 1 FROM research_review_responses r WHERE r.objection_id=o.id
                      AND r.actor=? AND r.action IN ('resolved','refuted'))) LIMIT 1
        """, (event["review_id"], OPERATOR)).fetchone():
            return "objection"
        return "review" if state == "completed" else "progress"
    if event["actor"] == OPERATOR and action in {"create", "edit", "start", "amend", "resume"}:
        return "operator"
    if action in {"claimed", "declared", "experiment_started", "preview_recorded", "evidence_verified", "recovered"}:
        return "progress"
    return "unknown"


def decide(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    """Classify the persisted source in the delivery snapshot, without dispatch or evidence exports."""
    if row["source"] == "signal":
        return _decision(shadow_signals.classify(conn, row))
    if row["source"] in ("observation", "proposal"):
        return _paper(conn, row)
    if row["source"] != "mission" or row["source_id"] != row["mission_id"]:
        return _decision("unknown")
    mission_id = row["mission_id"]
    event = conn.execute("""
        SELECT e.mission_id,e.action,e.actor,e.to_state,m.state,m.deadline,m.version,r.id AS review_id
        FROM research_events e JOIN research_missions m ON e.mission_id=m.id
        LEFT JOIN research_reviews r ON r.mission_id=m.id
        WHERE e.sequence=? AND e.mission_id=? AND e.version=? AND e.created_at=?
          AND m.owner=? AND m.origin='operator'
    """, (row["sequence"], mission_id, row["version"], row["created_at"], OPERATOR)).fetchone()
    if not event or event["version"] < row["version"]:
        return _decision("unknown")
    if event["version"] > row["version"]:
        return _decision("older")
    if event["state"] != event["to_state"]:
        return _decision("unknown")
    if event["action"] in {"complete", "review_completed", "close", "handoff"} and conn.execute("""
        SELECT 1 FROM research_events WHERE mission_id=? AND version=? AND action=? AND sequence<? LIMIT 1
    """, (mission_id, row["version"], event["action"], row["sequence"])).fetchone():
        return _decision("duplicate")

    totals = ledger.totals(conn, mission_id)
    pending = conn.execute("""
        SELECT COUNT(*) FROM research_reservations WHERE mission_id=? AND state NOT IN ('settled','released')
    """, (mission_id,)).fetchone()[0]
    evidence = conn.execute("""
        SELECT COUNT(*) FROM research_evidence WHERE mission_id=? AND kind='preview'
          AND measurement_json IS NOT NULL AND missing_reason IS NULL
    """, (mission_id,)).fetchone()[0]
    try:
        ledger.check_receipts(conn, mission_id)
        code = "usage" if pending else _classify(conn, event)
    except (Blocked, TypeError, ValueError):
        code = "usage"
        # A ledger mismatch can include a row marked settled. Its amount
        # cannot be certified from the mission reservation alone.
        if not pending:
            return _decision(code, evidence_count=evidence)
    return _decision(code, spent_microusd=totals["cost_microusd"], reserved_microusd=totals["pending_microusd"],
                     evidence_count=evidence, unresolved_count=pending)
