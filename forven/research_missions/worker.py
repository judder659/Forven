"""Single-step handler for Forven's existing worker pool. Never schedule mission creation."""

from __future__ import annotations

from datetime import datetime
import logging
import sqlite3
import time

from forven.db import get_db, get_db_immediate
from forven.research_missions import (
    authority, dispatch, execution, lifecycle, policy, repository as repo, review_tasks, review_worker,
)
from forven.research_missions.models import Blocked, TERMINAL
from forven.work_budget import work_budget

log = logging.getLogger(__name__)
_OPEN = "('active','blocked','paused','draft','proposed','awaiting_decision')"
# The original worker may have settled just after another worker parked a
# dispatched receipt. Finalization must also survive a restart at that point.
_LATE_RETURN = """
    SELECT a.* FROM research_attempts a JOIN research_reviews r ON r.attempt_id=a.id
      JOIN research_review_returns d ON d.review_id=r.id
      JOIN research_reservations b ON b.id=d.receipt_id AND b.mission_id=a.mission_id
    WHERE a.status='paused' AND a.step='review' AND a.failure_class='usage_review' AND b.state='settled'
    LIMIT 1"""


def has_work() -> bool:
    """A read-only check, including stopped work that needs acknowledgement."""
    now = policy.now()
    with get_db() as conn:
        return bool(conn.execute(
            f"""SELECT EXISTS(SELECT 1 FROM research_attempts WHERE status='queued')
                OR EXISTS(SELECT 1 FROM research_attempts WHERE status IN ('running','stopping') AND lease_until<=?)
                OR EXISTS({_LATE_RETURN})
                OR EXISTS(SELECT 1 FROM research_missions WHERE state IN {_OPEN} AND deadline<=?)""",
            (now, now),
        ).fetchone()[0])


def _recover(conn: sqlite3.Connection, mission: sqlite3.Row, attempt: sqlite3.Row, now: str) -> None:
    """Revoke the expired lease first. Unproven effects always require a decision."""
    if attempt["status"] == "stopping" or mission["state"] != "active":
        lifecycle.acknowledge(conn, mission, attempt, now)
        return
    lifecycle.hold_unconfirmed(conn, attempt, now)
    lifecycle.finish_attempt(conn, attempt, "interrupted", now, code="lease_expired",
                             reason="The previous comparison worker stopped responding.")
    repo.event(conn, mission["id"], "interrupted", now, payload={"attempt_id": attempt["id"]})
    experiment = repo.latest(conn, mission["id"])
    try:
        if mission["initiator"] != "operator":
            raise Blocked("interrupted", "The delegated worker stopped. Review the original assignment.")
        if attempt["attempt_number"] >= 2 or not experiment or experiment["id"] != attempt["experiment_id"]:
            raise Blocked("interrupted", "Review the interrupted task and its receipts before resuming.")
        details = lifecycle.enqueue(conn, mission, experiment, now)
    except Blocked as exc:
        lifecycle.block(conn, mission, now, exc)
        return
    repo.change(conn, mission, "active", "recovered", now, payload=details)


def _take(conn: sqlite3.Connection, *, delegated_only: bool = False) -> authority.Lease | review_tasks.ReviewLease | review_worker.Interrupted | bool:
    now = policy.now()
    restrict = " AND m.initiator!='operator'" if delegated_only else ""
    tasks = (" AND mission_id IN (SELECT id FROM research_missions WHERE initiator!='operator')"
             if delegated_only else "")
    due = conn.execute(
        repo.MISSIONS + f"""WHERE m.state IN {_OPEN} AND m.deadline<=?{restrict}
            ORDER BY m.deadline,m.sequence LIMIT 1""", (now,),
    ).fetchone()
    if due:
        if due["subject"] == "review":
            review_tasks.stop(conn, due, now, "The separate review deadline elapsed.", code="deadline")
        else:
            lifecycle.expire(conn, due, now)
        return True
    stale = conn.execute(
        f"""SELECT * FROM research_attempts WHERE status IN ('running','stopping') AND lease_until<=?{tasks}
           ORDER BY lease_until LIMIT 1""", (now,),
    ).fetchone()
    if not stale and not delegated_only:
        stale = conn.execute(_LATE_RETURN).fetchone()
    if stale:
        mission = repo.get(conn, stale["mission_id"])
        if mission["subject"] == "review":
            return review_worker.Interrupted(mission["id"], stale["id"], stale["lease"], stale["status"])
        else:
            _recover(conn, mission, stale, now)
        return True
    attempt = conn.execute(
        f"SELECT * FROM research_attempts WHERE status='queued'{tasks} ORDER BY created_at,rowid LIMIT 1",
    ).fetchone()
    if not attempt:
        return False
    mission = repo.get(conn, attempt["mission_id"])
    if mission["subject"] == "review":
        try:
            return review_tasks.claim(conn, mission, attempt, now)
        except Blocked as exc:
            review_tasks.stop(conn, mission, now, str(exc), code=exc.code)
            return True
    if mission["state"] != "active":
        lifecycle.acknowledge(conn, mission, attempt, now)
        return True
    lease = authority.Lease(
        mission["id"], attempt["experiment_id"], attempt["id"], attempt["task_id"], mission["version"],
        repo.new_id(), mission["deadline"],
    )
    try:
        dispatch.claim(conn, lease.task_id, now)
        conn.execute(
            """UPDATE research_attempts SET status='running',started_at=COALESCE(started_at,?),
                   updated_at=?,lease=?,lease_until=? WHERE id=? AND status='queued'""",
            (now, now, lease.token, authority.expires(now), lease.attempt_id),
        )
        authority.check(conn, lease, now, declared=False)
    except Blocked as exc:
        lifecycle.block(conn, mission, now, exc)
        return True
    repo.event(conn, mission["id"], "claimed", now, payload={"task_id": lease.task_id, "attempt_id": lease.attempt_id})
    return lease


def _stop(lease: authority.Lease, exc: Blocked) -> None:
    with get_db_immediate() as conn:
        now = policy.now()
        attempt = repo.current_attempt(conn, lease.mission_id)
        if not attempt or attempt["id"] != lease.attempt_id or attempt["lease"] != lease.token:
            return
        mission = repo.get(conn, lease.mission_id)
        if mission["deadline"] <= now and mission["state"] not in TERMINAL:
            lifecycle.expire(conn, mission, now)
            mission = repo.get(conn, lease.mission_id)
        if attempt["status"] == "stopping" or mission["state"] != "active":
            lifecycle.acknowledge(conn, mission, attempt, now)
        elif attempt["lease_until"] <= now:
            _recover(conn, mission, attempt, now)
        else:
            lifecycle.block(conn, mission, now, exc)


def process_one(
    *, delegated_only: bool = False, policy_version: int | None = None, runner_token: str | None = None,
) -> bool:
    """Perform a single housekeeping action or comparison. No lock spans a simulation."""
    with get_db_immediate() as conn:
        if runner_token is not None:
            from forven.research_missions import research_runner
            research_runner.require_current(conn, runner_token)
        if policy_version is not None:
            from forven.research_missions import research_policy
            current = research_policy.status(conn)
            if (not delegated_only or current["version"] != policy_version
                    or current["effective_mode"] not in ("assisted", "autonomous")):
                return False
        lease = _take(conn, delegated_only=True) if delegated_only else _take(conn)
    if isinstance(lease, bool):
        return lease
    if isinstance(lease, review_worker.Interrupted):
        review_worker.interrupt(lease, Blocked("lease_expired", "The review worker stopped. No retry was sent."))
        return True
    stop = review_worker.interrupt if isinstance(lease, review_tasks.ReviewLease) else _stop
    try:
        remaining = (datetime.fromisoformat(lease.deadline) - datetime.fromisoformat(policy.now())).total_seconds()
        with work_budget(time.monotonic() + max(0.0, remaining)):
            if isinstance(lease, review_tasks.ReviewLease):
                review_worker.run(lease)
            else:
                execution.run(lease)
    except authority.LostLease:
        stop(lease, Blocked("lost_lease", "The comparison lease or authorized scope changed."))
    except Blocked as exc:
        stop(lease, exc)
    except TimeoutError:
        stop(lease, Blocked("timeout", "The worker reached its time limit before verifying the result."))
    except Exception as exc:
        # An internal failure is not evidence against the hypothesis. Never copy
        # exception content, prompts, operator inputs or data paths to the task.
        log.error("Directed comparison %s stopped (%s)", lease.attempt_id, type(exc).__name__)
        stop(lease, Blocked("worker_error", "The worker could not verify this work. Review the attempt."))
    return True
