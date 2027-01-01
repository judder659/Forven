"""Operator-only read projection. Review eligibility is derived, never asserted by callers."""

from __future__ import annotations

import json
import sqlite3

from forven.db import get_db
from forven.research_missions import (
    assessments, ledger, policy, repository as repo, review_author, review_protocol as protocol, review_route,
    review_sources, review_tasks, skeptic_judgment,
)
from forven.research_missions.models import Blocked, OPERATOR
from forven.roster import is_experiment_review


def measured_context(packet: dict) -> list[dict]:
    """Explain the numbers without commissioning or crediting a model review.

    These annotations cannot change the frozen diagnostics, conclusion or holds.
    Prior exposure is already shown with the original declaration.
    """
    if any(row["required"] and row["status"] not in ("pass", "concern") for row in packet["diagnostics"]):
        return []
    items = []
    for reference in sorted(skeptic_judgment._notes(packet)):
        code, aliases = reference.split(":")
        if code == "prior":
            continue
        _, claim, rationale, _ = skeptic_judgment.NOTES[code]
        items.append({
            "code": code, "message": f"{claim} {rationale}",
            "evidence_ids": [packet["evidence"][skeptic_judgment.ALIASES.index(c)]["id"] for c in aliases],
        })
    return items


def _actions(actor: str, author: str, objection: dict, *, can_ask: bool = False) -> list[str]:
    replies = objection["responses"]
    if (actor not in (OPERATOR, author) or is_experiment_review(actor)
            or any(r["action"] != "respond" for r in replies)):
        return []
    actions = [] if replies else ["respond"]
    if actor == OPERATOR and actor != author:
        if can_ask and not replies:
            actions.append("ask_author")
        # A disposition cannot repair an invalid measurement or supply missing
        # required evidence. Those cases need a separate declared revision.
        if objection.get("severity") == "minor" or (
            objection.get("kind") == "concern" and objection.get("code")
        ):
            actions.extend(["resolved", "refuted"])
        actions.extend(["accepted_risk", "escalated"])
    return actions


def _objections(
    conn: sqlite3.Connection, review_id: str, *, writable: bool, author: str, body: dict, can_ask: bool,
) -> list[dict]:
    results = []
    for row in conn.execute("SELECT * FROM research_objections WHERE review_id=? ORDER BY rowid", (review_id,)):
        item = {k: row[k] for k in ("kind", "severity", "claim", "rationale", "suggested_check")}
        item["evidence_ids"] = json.loads(row["evidence_json"])
        original = body["objections"][len(results)]
        if "code" in original:
            item["code"] = original["code"]
        if item != original:
            raise Blocked("invalid_review", "The saved objection does not match the first review.")
        item.update(id=row["id"], responses=[])
        for reply in conn.execute(
            """SELECT * FROM research_review_responses WHERE review_id=? AND objection_id=? ORDER BY rowid""",
            (review_id, row["id"]),
        ):
            item["responses"].append({
                **{key: reply[key] for key in ("actor", "action", "reason", "created_at")},
                "evidence_ids": json.loads(reply["evidence_json"]),
            })
        item["allowed_actions"] = _actions(OPERATOR, author, item, can_ask=can_ask) if writable else []
        results.append(item)
    if len(results) != len(body["objections"]):
        raise Blocked("invalid_review", "The saved objections are incomplete.")
    return results


def events(experiment_id: str, *, cursor: int = 0, limit: int = 20) -> dict:
    """Private timeline across all assignments, including cancelled unsent requests.

    Never expose packet bodies, task data, worker errors or provider receipts.
    Paging backward by sequence is stable when another decision arrives.
    """
    with get_db() as conn:
        conn.execute("BEGIN")
        assessments.experiment(conn, experiment_id)
        rows = conn.execute(
            """SELECT r.id AS review_id,CAST(e.sequence AS TEXT) AS sequence,
                      e.actor,e.action,e.created_at,
                      CASE WHEN e.actor=? THEN e.reason END AS reason
               FROM research_reviews r JOIN research_events e ON e.mission_id=r.mission_id
               WHERE r.experiment_id=? AND (?=0 OR e.sequence<?)
               ORDER BY e.sequence DESC LIMIT ?""",
            (OPERATOR, experiment_id, cursor, cursor, limit + 1),
        ).fetchall()
        items = [dict(row) for row in rows[:limit]]
        return {
            "experiment_id": experiment_id, "version": _version(conn, experiment_id), "items": items,
            "next_cursor": items[-1]["sequence"] if len(rows) > limit else None,
        }


def _version(conn: sqlite3.Connection, experiment_id: str) -> int:
    return conn.execute(
        """SELECT COUNT(*)+1 FROM research_events e JOIN research_reviews r ON r.mission_id=e.mission_id
           WHERE r.experiment_id=?""", (experiment_id,),
    ).fetchone()[0]


def _latest(conn: sqlite3.Connection, experiment_id: str) -> sqlite3.Row | None:
    return conn.execute(
        """SELECT r.*,m.state AS mission_state,m.deadline,m.reason,a.status,t.body_json,t.body_digest,t.completed_at,
                  EXISTS(SELECT 1 FROM research_reservations b WHERE b.mission_id=m.id
                         AND b.state<>'released') AS attempted,
                  EXISTS(SELECT 1 FROM research_reservations b
                         JOIN agent_call_reservations c ON c.id=b.id AND c.agent_id=a.role AND c.task_id=a.task_id
                         WHERE b.mission_id=m.id
                         AND b.state='held' AND b.provider_receipt_json IS NOT NULL) AS can_reconcile
           FROM research_reviews r JOIN research_missions m ON m.id=r.mission_id
           JOIN research_attempts a ON a.id=r.attempt_id LEFT JOIN research_review_reports t ON t.review_id=r.id
           WHERE r.experiment_id=? ORDER BY r.rowid DESC LIMIT 1""", (experiment_id,),
    ).fetchone()


def project(conn: sqlite3.Connection, exp: sqlite3.Row, *, issue: str | None = None) -> dict:
    experiment_id = exp["id"]
    snapshot = conn.execute("SELECT * FROM research_assessments WHERE experiment_id=?", (experiment_id,)).fetchone()
    version = _version(conn, experiment_id)
    row = _latest(conn, experiment_id)
    terms = review_route.terms()
    available = None
    try:
        review_tasks.require_enabled(conn)
    except Blocked as exc:
        available = str(exc)
    if snapshot:
        try:
            assessments.current(conn, exp, snapshot)
            if not review_route.permits(exp, snapshot):
                available = "The local qualification is restricted to one synthetic comparison."
        except Blocked as exc:
            issue = str(exc)
    else:
        issue = "Only complete comparisons with a Phase 2 declaration have review evidence."
    if row and (row["model"], row["route"]) != (terms["model"], terms["provider"]):
        # Retain the original allowance for stop and reconciliation. Never substitute a route.
        terms = dict({
            ledger.SKEPTIC_ROUTE[0]: review_route.LOCAL_TERMS,
            review_route.OAUTH_TERMS["provider"]: review_route.OAUTH_TERMS,
        }.get(row["route"], protocol.TERMS))
        available = "The original review route is unavailable."
    fresh = snapshot is not None and not issue
    writable = fresh and not available
    review = None
    objections = []
    actions = []
    reason = issue or available
    state = "stale" if snapshot and issue else "unreviewed"
    author = None
    summary = None
    if row:
        usage_issue = None
        try:
            ledger.check_receipts(conn, row["mission_id"])
        except Blocked as exc:
            usage_issue = str(exc)
            writable = False
        active = row["status"] in ("queued", "running")
        if active:
            actions.append("cancel")
            if row["deadline"] <= policy.now():
                state, reason = "blocked", "The review deadline elapsed. Stop the pending task."
            elif fresh:
                state = row["status"] if writable else "blocked"
        elif usage_issue and fresh:
            state = "blocked"
            reason = "Review usage is unconfirmed. The saved evidence is available. No retry will be sent."
        elif row["body_json"] and fresh:
            state = "reviewed"
        elif fresh:
            state = "blocked"
            reason = available or row["reason"] or "The review did not complete."
        if state == "blocked" and not active and not row["attempted"] and writable:
            actions.append("request")
        if row["status"] == "paused":
            actions.append("cancel")
            if not usage_issue and fresh:
                reason = "The original receipt was settled. The worker will verify the saved response."
        if not active and row["can_reconcile"]:
            actions.append("reconcile")
            state = "blocked"
            reason = "A saved review receipt needs reconciliation. No new request will be sent."
        author = json.loads(exp["plan_json"])["declaration"]["author"]
        if row["body_json"]:
            try:
                body = json.loads(row["body_json"])
                if repo.digest(body) != row["body_digest"]:
                    raise Blocked("invalid_review", "The original review changed.")
                respond = writable and state == "reviewed"
                objections = _objections(
                    conn, row["id"], writable=respond, author=author, body=body,
                    can_ask=respond and bool(body["objections"]) and review_author.available(conn, exp),
                )
                summary = body["summary"]
            except (Blocked, TypeError, ValueError, IndexError, KeyError, RecursionError):
                state, reason, objections = "blocked", "The saved review cannot be verified.", []
        review = {
            **{k: row[k] for k in ("id", "mission_id", "reviewer", "route", "independence", "created_at", "completed_at")},
            "summary": summary,
            "usage": ledger.totals(conn, row["mission_id"]), "objections": objections,
        }
    elif writable:
        actions.append("request")
    elif fresh:
        state = "blocked"
    rows = json.loads(snapshot["diagnostics_json"]) if snapshot else []
    packet = json.loads(snapshot["packet_json"]) if snapshot else None
    declared = json.loads(exp["plan_json"])["declaration"]["diagnostics"] if snapshot else []
    holds = protocol.holds(current=fresh, reviewed=state == "reviewed", independent=False, author=author,
                           rows=rows, declared=declared, objections=objections, conclusion=exp["conclusion"], observation=True)
    return {
        "experiment_id": experiment_id, "revision": exp["revision"], "plan_digest": exp["plan_digest"],
        "version": version, "packet_digest": snapshot["packet_digest"] if snapshot else "",
        "mode": "observation", "state": state, "allowed_actions": actions, "reason": reason,
        "diagnostics": rows, "eligible": not holds, "holds": holds, "terms": terms, "review": review,
        "evidence_ids": [p["id"] for p in packet["evidence"]] if packet else [],
        "measured_context": measured_context(packet) if fresh and policy.phase2_enabled() else [],
    }


def detail(experiment_id: str) -> dict:
    with get_db() as conn:
        conn.execute("BEGIN")
        exp = assessments.experiment(conn, experiment_id)
        return project(conn, exp, issue=review_sources.check(conn, exp).issue(conn, exp))
