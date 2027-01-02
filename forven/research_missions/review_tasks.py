"""Assign one separately funded, packet-only task. No generic task transitions or retries."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import json
import sqlite3

from forven import cost_pricing
from forven.agents import experiment_review
from forven.db import task_approval_blocks_resume, tool_outcome_unknown
from forven.research_missions import (
    assessments, authority, dispatch, ledger, lifecycle, repository as repo, review_protocol as protocol, review_route,
)
from forven.research_missions.models import Blocked, MissionError, OPERATOR, TERMINAL
from forven.roster import REVIEW_TASK_TYPE, SKEPTIC_ID


@dataclass(frozen=True)
class ReviewLease:
    mission_id: str
    review_id: str
    attempt_id: str
    task_id: int
    token: str
    deadline: str


def require_enabled(conn: sqlite3.Connection) -> None:
    try:
        experiment_review.require_review_enabled(conn)
    except ValueError as exc:
        raise Blocked("disabled", str(exc)) from exc
    terms = review_route.terms()
    if terms == review_route.OAUTH_TERMS:
        if cost_pricing.resolve_rate("openai", terms["model"]) != (2.0, 10.0):
            raise Blocked("price_unavailable", "The subscription reference rate changed.")
    elif cost_pricing.resolve_rate(terms["provider"], terms["model"]) != (0.0, 0.0):
        raise Blocked("price_unavailable", "The verified offline review rate is unavailable.")


def enqueue(conn: sqlite3.Connection, experiment_id: str, command: protocol.ReviewCommand, now: str) -> None:
    """The operator authorizes a new terminal budget, even if the source mission has expired."""
    review_id, mission_id, attempt_id = repo.new_id(), repo.new_id(), repo.new_id()
    terms = review_route.terms()
    deadline = (datetime.fromisoformat(now) + timedelta(seconds=terms["timeout_seconds"])).isoformat(
        timespec="microseconds",
    )
    conn.execute(
        """INSERT INTO research_missions
           (id,objective,origin,owner,state,version,market,timeframe,source,rule_digest,
            max_experiments,max_tokens,max_cost_microusd,deadline,created_at,updated_at)
           VALUES(?,'Review one frozen comparison','operator',?,'active',1,'','','synthetic',?,1,?,?,?,?,?)""",
        (mission_id, OPERATOR, command.packet_digest, command.max_tokens, command.max_cost_microusd, deadline, now, now),
    )
    conn.execute("INSERT INTO research_studies(mission_id,schema_version,subject) VALUES(?,2,'review')", (mission_id,))
    try:
        task_id = experiment_review.assign_experiment_review(
            conn, mission_id=mission_id, experiment_id=experiment_id, attempt_id=attempt_id,
            packet_digest=command.packet_digest,
        )
    except ValueError as exc:
        raise MissionError(str(exc)) from exc
    task = conn.execute("SELECT display_id FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
    conn.execute(
        """INSERT INTO research_attempts
           (id,mission_id,step,attempt_number,dispatch_key,task_id,task_display_id,role,status,created_at,updated_at)
           VALUES(?,?,'review',1,?,?,?,?,'queued',?,?)""",
        (attempt_id, mission_id, f"review/{review_id}/1", task_id, task["display_id"], SKEPTIC_ID, now, now),
    )
    conn.execute(
        """INSERT INTO research_reviews(id,experiment_id,packet_digest,mission_id,attempt_id,reviewer,
            route,model,independence,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (review_id, experiment_id, command.packet_digest, mission_id, attempt_id, SKEPTIC_ID,
         terms["provider"], terms["model"], review_route.notice(), now),
    )
    repo.event(conn, mission_id, "create", now, actor=OPERATOR, command_id=command.command_id, reason=command.reason,
               payload={"experiment_id": experiment_id, "review_id": review_id, "terms": terms})


def _task(conn: sqlite3.Connection, attempt: sqlite3.Row, review: sqlite3.Row) -> sqlite3.Row:
    task = conn.execute("SELECT * FROM agent_tasks WHERE id=?", (attempt["task_id"],)).fetchone()
    expected = {
        "origin_mode": "experiment_review", "mission_id": review["mission_id"], "attempt_id": review["attempt_id"],
        "experiment_id": review["experiment_id"], "packet_digest": review["packet_digest"],
    }
    try:
        payload = json.loads(task["input_data"]) if task else None
    except (ValueError, TypeError):
        payload = None
    if (not task or task["display_id"] != attempt["task_display_id"] or task["type"] != REVIEW_TASK_TYPE
            or task["agent_id"] != SKEPTIC_ID or task["strategy_id"] is not None or task["source"] != "user"
            or task["assigned_by"] != "brain" or payload != expected or attempt["step"] != "review"
            or attempt["role"] != SKEPTIC_ID or attempt["experiment_id"] is not None
            or attempt["dispatch_key"] != f"review/{review['id']}/1" or attempt["attempt_number"] != 1):
        raise Blocked("task_mismatch", "The authorized review task or evidence reference changed.")
    return task


def receipt_wait(conn: sqlite3.Connection, attempt: sqlite3.Row, *, pause: bool) -> None:
    """Keep a receipt hold outside the generic task retry path. Only its own lease can resume it."""
    review = conn.execute("SELECT * FROM research_reviews WHERE attempt_id=?", (attempt["id"],)).fetchone()
    if not review:
        raise Blocked("task_mismatch", "The original review assignment is missing.")
    task = _task(conn, attempt, review)
    before, after = ("mission_running", "mission_paused") if pause else ("mission_paused", "mission_running")
    if task["status"] != before or task["completed_at"] or task["dismissed_at"]:
        raise Blocked("task_state", "The original review task is no longer available.")
    conn.execute("UPDATE agent_tasks SET status=? WHERE id=?", (after, task["id"]))


def verify(
    conn: sqlite3.Connection, lease: ReviewLease, now: str, *, queued: bool = False, reservation: str | None = None,
) -> tuple[sqlite3.Row, sqlite3.Row, sqlite3.Row]:
    """Fence admission, send and publication with the current profile, task, lease and evidence."""
    mission = repo.get(conn, lease.mission_id)
    attempt = repo.current_attempt(conn, lease.mission_id)
    review = conn.execute(
        "SELECT * FROM research_reviews WHERE id=? AND mission_id=? AND attempt_id=?",
        (lease.review_id, lease.mission_id, lease.attempt_id),
    ).fetchone()
    terms = review_route.terms()
    if (not attempt or not review or attempt["id"] != lease.attempt_id or attempt["task_id"] != lease.task_id
            or mission["subject"] != "review" or mission["state"] != "active" or mission["version"] != 1
            or mission["deadline"] != lease.deadline or mission["rule_digest"] != review["packet_digest"]
            or mission["max_tokens"] != terms["max_tokens"] or mission["max_cost_microusd"] != terms["max_cost_microusd"]
            or review["reviewer"] != SKEPTIC_ID or review["model"] != terms["model"]
            or review["route"] != terms["provider"] or review["independence"] != review_route.notice()
            or (queued and attempt["status"] != "queued")
            or (not queued and (attempt["status"] != "running" or attempt["lease"] != lease.token
                                or not attempt["lease_until"] or attempt["lease_until"] <= now))):
        raise Blocked("lost_lease", "The review task or its authority changed.")
    if mission["deadline"] <= now:
        raise Blocked("deadline", "The separately authorized review expired.")
    require_enabled(conn)
    task = _task(conn, attempt, review)
    if (task["status"] != ("mission_pending" if queued else "mission_running") or task["dismissed_at"]
            or task["retry_at"] or task_approval_blocks_resume(conn, task["id"], task["display_id"])
            or tool_outcome_unknown(conn, task["id"]) or dispatch._outstanding(conn, task["id"], reservation)):
        raise Blocked("task_state", "The review task has an outstanding decision, call or changed status.")
    exp = assessments.experiment(conn, review["experiment_id"])
    snapshot = conn.execute(
        "SELECT * FROM research_assessments WHERE experiment_id=? AND packet_digest=?",
        (review["experiment_id"], review["packet_digest"]),
    ).fetchone()
    if (not snapshot or not review_route.permits(exp, snapshot)
            or json.loads(exp["plan_json"])["declaration"]["author"].casefold() == SKEPTIC_ID.casefold()
            or exp["mission_id"] == lease.mission_id):
        raise Blocked("independence", "An independent, verified assessment is required.")
    assessments.current(conn, exp, snapshot)
    ledger.check_capacity(conn, mission)
    ledger.check_receipts(conn, mission["id"])
    return mission, exp, snapshot


def claim(conn: sqlite3.Connection, mission: sqlite3.Row, attempt: sqlite3.Row, now: str) -> ReviewLease:
    review = conn.execute("SELECT id FROM research_reviews WHERE attempt_id=?", (attempt["id"],)).fetchone()
    if not review:
        raise Blocked("task_mismatch", "The original review assignment is missing.")
    lease = ReviewLease(mission["id"], review["id"], attempt["id"], attempt["task_id"], repo.new_id(), mission["deadline"])
    verify(conn, lease, now, queued=True)
    conn.execute("UPDATE agent_tasks SET status='mission_running',started_at=? WHERE id=?", (now, attempt["task_id"]))
    conn.execute(
        """UPDATE research_attempts SET status='running',started_at=?,updated_at=?,lease=?,lease_until=?
           WHERE id=? AND status='queued'""", (now, now, lease.token, authority.expires(now), attempt["id"]),
    )
    repo.event(conn, mission["id"], "claimed", now, payload={"attempt_id": attempt["id"]})
    return lease


def stop(conn: sqlite3.Connection, mission: sqlite3.Row, now: str, reason: str, *,
         code: str, actor: str = "worker", command_id: str | None = None) -> None:
    """Do not requeue, claim another role's task, or release a possible charge."""
    if mission["state"] in TERMINAL:
        return
    attempt = repo.current_attempt(conn, mission["id"])
    state = "cancelled" if code == "cancel" else "expired" if code == "deadline" else "failed"
    if attempt:
        lifecycle.hold_unconfirmed(conn, attempt, now)
        review = conn.execute("SELECT * FROM research_reviews WHERE attempt_id=?", (attempt["id"],)).fetchone()
        if review:
            try:
                task = _task(conn, attempt, review)
            except Blocked:
                repo.event(conn, mission["id"], "task_unavailable", now)
            else:
                conn.execute(
                    """UPDATE agent_tasks SET status=?,error=?,completed_at=? WHERE id=?
                       AND status IN ('mission_pending','mission_running','mission_paused')""",
                    ("cancelled" if state == "cancelled" else "blocked",
                     "Operator cancelled the review." if code == "cancel" else reason, now, task["id"]),
                )
        conn.execute(
            """UPDATE research_attempts SET status=?,failure_class=?,lease=NULL,lease_until=NULL,
               updated_at=?,ended_at=? WHERE id=?""",
            ("cancelled" if state == "cancelled" else "blocked", code, now, now, attempt["id"]),
        )
    repo.change(conn, mission, state, code, now, reason=reason, actor=actor, command_id=command_id)
