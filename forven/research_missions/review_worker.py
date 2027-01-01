"""A single M5-funded observation with no tools, fallback, history or implicit retry."""

from __future__ import annotations

from dataclasses import dataclass
import json
import sqlite3

from forven import agent_billing
from forven.db import get_db, get_db_immediate
from forven.research_missions import (
    authority, budgets, declarations, ledger, lifecycle, mission_receipts, policy, repository as repo, review_route, review_sources,
    review_tasks,
)
from forven.research_missions.models import Blocked
from forven.roster import SKEPTIC_ID
from forven.work_budget import check_work_budget


@dataclass(frozen=True)
class Interrupted:
    """An observed stop, never permission to dispatch. The worker rechecks it after reading the source."""
    mission_id: str
    attempt_id: str
    token: str | None
    status: str


def _current_source(attempt_id: str) -> review_sources.CheckedSource | None:
    """Reopen local inputs after a response, outside the settlement and publication writers."""
    with get_db() as conn:
        conn.execute("BEGIN")
        exp = conn.execute(
            """SELECT e.* FROM research_reviews r JOIN research_experiments e ON e.id=r.experiment_id
               JOIN research_review_returns d ON d.review_id=r.id
               JOIN research_reservations b ON d.receipt_id=b.id AND b.state='settled'
               WHERE r.attempt_id=?""", (attempt_id,),
        ).fetchone()
        if exp and policy.phase2_enabled():
            return review_sources.check(conn, exp)
    return None


def _request(lease: review_tasks.ReviewLease, exp: sqlite3.Row, snapshot: sqlite3.Row) -> str:
    return review_route.request_digest(lease.review_id, exp, snapshot, review_route.terms())


def _reserve(lease: review_tasks.ReviewLease) -> tuple[agent_billing.Call, str, dict, str]:
    terms = review_route.terms()
    with get_db_immediate() as conn:
        now = policy.now()
        mission, exp, snapshot = review_tasks.verify(conn, lease, now)
        request = _request(lease, exp, snapshot)
        check_work_budget()
        call = budgets._allocate(
            conn, mission, task_id=lease.task_id, call_key=f"review/{lease.review_id}/1", request_digest=request,
            agent=SKEPTIC_ID, provider=terms["provider"], model=terms["model"], tokens=terms["max_tokens"],
            micros=terms["max_cost_microusd"], timestamp=now,
        )
        source = repo.public_mission(conn, exp["mission_id"])
    # Re-open the source fingerprint before contact, without a writer or any
    # expanded research period. No source records go to the review adapter.
    plan = json.loads(exp["plan_json"])
    with get_db() as reader:
        checked = review_sources.check(reader, exp)
    if plan["source"] != "local":
        declarations.engine(source).revalidate(plan, expected_digest=exp["plan_digest"])
    with get_db_immediate() as conn:
        now = policy.now()
        _, exp, snapshot = review_tasks.verify(conn, lease, now, reservation=call.id)
        row = conn.execute(
            """SELECT 1 FROM research_reservations r JOIN agent_call_reservations c ON c.id=r.id
               WHERE r.id=? AND r.mission_id=? AND r.task_id=? AND r.call_key=? AND r.request_digest=?
                 AND r.max_tokens=? AND r.max_cost_microusd=? AND r.route=? AND r.price_basis=? AND c.agent_id=?""",
            (call.id, lease.mission_id, lease.task_id, f"review/{lease.review_id}/1", request,
             terms["max_tokens"], terms["max_cost_microusd"], terms["provider"], terms["model"], SKEPTIC_ID),
        ).fetchone()
        if not row or request != _request(lease, exp, snapshot):
            raise Blocked("usage_review", "The approved review reservation changed.")
        checked.require(conn, exp)
        now = _check_window(conn, lease)
        check_work_budget()
        ledger.dispatch_reserved(conn, call.id, now)
    return call, request, json.loads(snapshot["packet_json"]), exp["conclusion"]


def _check_window(conn: sqlite3.Connection, lease: review_tasks.ReviewLease) -> str:
    """Re-read wall time after expensive checks, including settlement and restart paths."""
    now = policy.now()
    if now >= lease.deadline:
        raise Blocked("deadline", "The separate review deadline elapsed.")
    if not conn.execute(
        """SELECT 1 FROM research_attempts WHERE id=? AND status='running' AND lease=? AND lease_until>?""",
        (lease.attempt_id, lease.token, now),
    ).fetchone():
        raise Blocked("lost_lease", "The review lease expired during verification.")
    return now


def _publish(
    conn: sqlite3.Connection, lease: review_tasks.ReviewLease, now: str, checked_plan: review_sources.CheckedSource | None,
) -> None:
    returned = conn.execute(
        "SELECT * FROM research_review_returns WHERE review_id=?", (lease.review_id,),
    ).fetchone()
    if not returned:
        raise Blocked("invalid_review", "No verified response was received. The review remains unavailable.")
    call_id = returned["receipt_id"]
    response = json.loads(returned["response_json"])
    if returned["response_digest"] != repo.digest(response) or returned["received_at"] >= lease.deadline:
        raise Blocked("invalid_review", "The original response or review window cannot be verified.")
    mission, exp, snapshot = review_tasks.verify(conn, lease, now)
    if not checked_plan or checked_plan.plan_digest != exp["plan_digest"]:
        raise Blocked("stale", "The source evidence changed after dispatch. The saved charge is retained.")
    receipt = conn.execute(
        """SELECT * FROM research_reservations WHERE id=? AND mission_id=? AND task_id=?
           AND state='settled' AND request_digest=?""",
        (call_id, lease.mission_id, lease.task_id, _request(lease, exp, snapshot)),
    ).fetchone()
    if not review_route.verified_receipt(receipt):
        raise Blocked("usage_review", "The review charge could not be verified.")
    # Use the pristine immutable packet again, never an object the adapter could mutate.
    body = review_route.validate(json.loads(snapshot["packet_json"]), response, exp["conclusion"])
    checked_plan.require(conn, exp)
    now = _check_window(conn, lease)
    check_work_budget()
    conn.execute(
        """INSERT INTO research_review_reports(review_id,receipt_id,body_json,body_digest,completed_at)
           VALUES(?,?,?,?,?)""", (lease.review_id, call_id, repo.encode(body), repo.digest(body), now),
    )
    for item in body["objections"]:
        conn.execute(
            """INSERT INTO research_objections
               (id,review_id,kind,severity,claim,rationale,suggested_check,evidence_json)
               VALUES(?,?,?,?,?,?,?,?)""",
            (repo.new_id(), lease.review_id, item["kind"], item["severity"], item["claim"],
             item["rationale"], item["suggested_check"], repo.encode(item["evidence_ids"])),
        )
    conn.execute(
        """UPDATE research_attempts SET status='completed',lease=NULL,lease_until=NULL,updated_at=?,ended_at=?
           WHERE id=?""", (now, now, lease.attempt_id),
    )
    conn.execute(
        """UPDATE agent_tasks SET status='done',completed_at=?,output_data=? WHERE id=?""",
        (now, repo.encode({"review_id": lease.review_id, "experiment_id": exp["id"]}), lease.task_id),
    )
    repo.change(conn, mission, "completed", "review_completed", now, actor=SKEPTIC_ID,
                summary="Review observation recorded.", payload={"review_id": lease.review_id})


def _finish(lease: review_tasks.ReviewLease) -> None:
    checked_plan = _current_source(lease.attempt_id)
    with get_db_immediate() as conn:
        _publish(conn, lease, policy.now(), checked_plan)


def run(lease: review_tasks.ReviewLease) -> None:
    call, digest, packet, conclusion = _reserve(lease)
    response, incoming, outgoing = review_route.invoke(packet)
    usage = {
        "id": call.id, "request_digest": digest, "input_tokens": incoming,
        "output_tokens": outgoing,
        "cost_microusd": (mission_receipts.estimated_microusd(incoming, outgoing)
                          if call.provider == mission_receipts.OAUTH_REHEARSAL[0] else 0),
    }
    # Even a malformed critique or a concurrent operator stop incurred the call.
    with get_db_immediate() as conn:
        now = policy.now()
        ledger.save_provider_receipt(conn, call.id, usage, now)
        try:
            review_route.validate(packet, response, conclusion)
        except Blocked:
            # Do not persist invalid data or lose an independently verified charge.
            pass
        else:
            conn.execute(
                """INSERT INTO research_review_returns
                   (review_id,receipt_id,response_json,response_digest,received_at) VALUES(?,?,?,?,?)""",
                (lease.review_id, call.id, repo.encode(response), repo.digest(response), now),
            )
    agent_billing.settle_call(call.id, usage)
    _finish(lease)


def recover(
    conn: sqlite3.Connection, mission: sqlite3.Row, attempt: sqlite3.Row, now: str,
    checked_plan: review_sources.CheckedSource | None,
) -> bool:
    """Recover a captured response only. This path has no request or allocation capability."""
    saved = conn.execute(
        """SELECT r.id,b.state FROM research_reviews r
           JOIN research_review_returns d ON d.review_id=r.id
           JOIN research_reservations b ON b.id=d.receipt_id AND b.mission_id=r.mission_id
           WHERE r.attempt_id=? AND b.task_id=? AND b.provider_receipt_json IS NOT NULL""",
        (attempt["id"], attempt["task_id"]),
    ).fetchone()
    if (not saved or mission["state"] != "active" or mission["deadline"] <= now
            or attempt["status"] not in ("running", "paused")):
        return False
    if saved["state"] in ("dispatched", "held"):
        if attempt["status"] == "paused":
            return False
        try:
            review_tasks.receipt_wait(conn, attempt, pause=True)
        except Blocked:
            return False
        lifecycle.hold_unconfirmed(conn, attempt, now)
        conn.execute(
            """UPDATE research_attempts SET status='paused',failure_class='usage_review',
               lease=NULL,lease_until=NULL,updated_at=? WHERE id=?""", (now, attempt["id"]),
        )
        repo.event(conn, mission["id"], "review_receipt_pending", now)
        return True
    if saved["state"] != "settled":
        return False
    lease = review_tasks.ReviewLease(
        mission["id"], saved["id"], attempt["id"], attempt["task_id"], repo.new_id(), mission["deadline"],
    )
    conn.execute("SAVEPOINT publish_returned_review")
    try:
        if attempt["status"] == "paused":
            review_tasks.receipt_wait(conn, attempt, pause=False)
        conn.execute(
            """UPDATE research_attempts SET status='running',failure_class=NULL,lease=?,lease_until=?,updated_at=?
               WHERE id=?""", (lease.token, authority.expires(now), now, attempt["id"]),
        )
        _publish(conn, lease, now, checked_plan)
    except (Blocked, TimeoutError):
        conn.execute("ROLLBACK TO publish_returned_review")
        return False
    finally:
        conn.execute("RELEASE publish_returned_review")
    return True


def interrupt(lease: review_tasks.ReviewLease | Interrupted, error: Blocked) -> None:
    checked_plan = None if error.code == "stale" else _current_source(lease.attempt_id)
    with get_db_immediate() as conn:
        now = policy.now()
        attempt = repo.current_attempt(conn, lease.mission_id)
        if not attempt or attempt["id"] != lease.attempt_id or attempt["lease"] != lease.token:
            return
        if isinstance(lease, Interrupted) and (
            attempt["status"] != lease.status or (attempt["lease_until"] and attempt["lease_until"] > now)
        ):
            return
        mission = repo.get(conn, lease.mission_id)
        if recover(conn, mission, attempt, now, checked_plan):
            return
        review_tasks.stop(conn, mission, now, str(error), code=error.code)
