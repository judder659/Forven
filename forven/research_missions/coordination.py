"""Bounded paper rehearsal. A receipt cannot authorize follow-up work."""

from __future__ import annotations

from contextlib import contextmanager
from collections.abc import Iterator
from datetime import datetime
import json
import re
import sqlite3
import time

from forven.db import get_db, get_db_best_effort, get_db_immediate, kv_read_scope
from forven.research_missions import events, policy, shadow_decisions, shadow_signals
from forven.research_missions.models import MissionError, OPERATOR
from forven.work_budget import WorkDeadlineExceeded, check_work_budget, remaining_time, work_budget

BATCH = 16
_DRAIN_SECONDS = 3.0
_LABELS = {
    "create": "Mission created", "start": "Start decision", "pause": "Pause decision", "resume": "Resume decision",
    "edit": "Draft edited", "cancel": "Cancellation", "amend": "Scope amended", "reconcile": "Reconciliation",
    "close": "Operator closure", "handoff": "Validation handoff", "complete": "Comparison complete",
    "review_completed": "Review recorded", "review_receipt_pending": "Review receipt pending",
    "blocked": "Work blocked", "claimed": "Worker claim", "declared": "Plan frozen",
    "experiment_started": "Experiment started", "preview_recorded": "Measurement recorded",
    "evidence_verified": "Evidence checked", "usage_held": "Usage on hold", "usage_reserved": "Usage reserved",
    "usage_dispatched": "Request sent", "usage_released": "Reservation released",
    "usage_conflict": "Usage disputed", "usage_settled": "Usage settled", "usage_overrun": "Usage overrun",
    "recovered": "Worker recovery", "interrupted": "Worker interrupted", "expire": "Deadline reached",
    "deadline": "Review deadline reached",
}


def _require() -> None:
    if not policy.shadow_enabled():
        raise MissionError("Shadow replay requires the isolated paper rehearsal and a separate opt-in.", 503)


def _reconcile(conn: sqlite3.Connection) -> None:
    for source, query in events.HEADERS.items():
        rows = conn.execute(query + " WHERE sequence>? ORDER BY sequence LIMIT ?", (events.cursor(conn, source), BATCH)).fetchall()
        for row in rows:
            events.enqueue(conn, source=source, **dict(row))
        if rows:
            events.advance(conn, source, rows[-1]["sequence"])


def _decide(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    result = shadow_decisions.decide(conn, row)
    if not shadow_decisions.valid_decision(result):
        raise ValueError("Unrecognized decision")
    return result


def _item(row: sqlite3.Row) -> dict:
    decision = None
    if row["state"] == "delivered":
        decision = json.loads(row["decision_json"])
        if not shadow_decisions.valid_decision(decision):
            raise ValueError("Invalid receipt")
    mission_id = row["public_id"]
    if mission_id is not None and not re.fullmatch("[a-f0-9]{32}", mission_id):
        mission_id = None
    at = None
    if row["last_error"] != "invalid_header":
        stamp = datetime.fromisoformat(row["created_at"])
        if stamp.tzinfo is None:
            raise ValueError("Missing event time zone")
        at = stamp.isoformat()
    label = _LABELS.get(row["action"], "Mission update")
    if row["source"] == "signal":
        label = "Local data check" if mission_id else "Creation queue check"
    elif row["source"] == "observation":
        label = "Paper week saved"
    elif row["source"] == "proposal":
        label = {"open": "Proposal recorded", "dismissed": "Proposal dismissed",
                 "drafted": "Draft linked"}.get(row["proposal_state"], "Proposal update")
    if row["last_error"] == "invalid_header":
        label = "Unverified event time or version"
    elif row["last_error"] == "lease_expired":
        label += " · Last check expired"
    elif row["last_error"] == "decision_failed":
        label += " · Last check failed"
    return {
        **{k: row[k] for k in ("id", "source", "version", "state", "attempts")},
        "mission_id": mission_id, "event": label, "created_at": at, "decision": decision,
    }


@contextmanager
def _errors() -> Iterator[None]:
    try:
        yield
    except WorkDeadlineExceeded as exc:
        raise MissionError("The shadow check timed out. Refresh to inspect saved receipts.", 408) from exc
    except sqlite3.OperationalError as exc:
        if getattr(exc, "sqlite_errorcode", 0) & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise MissionError("Profile busy. Refresh the queue before retrying.", 423) from exc
        raise MissionError("Shadow storage is unavailable.", 503) from exc
    except (sqlite3.DatabaseError, ValueError, TypeError, OverflowError, RecursionError) as exc:
        raise MissionError("Shadow records could not be verified.", 503) from exc


def status() -> dict:
    """One read snapshot. Never lease, repair, call a worker or refresh evidence."""
    from forven.research_missions import shadow_clock

    _require()
    with _errors(), get_db() as conn:
        conn.execute("BEGIN")
        counts = dict(conn.execute("""SELECT state,COUNT(*) FROM research_outbox
                                      WHERE consumer=? GROUP BY state""", (events.CONSUMER,)))
        receipts = conn.execute("SELECT COUNT(*) FROM research_delivery_receipts WHERE consumer=?",
                                (events.CONSUMER,)).fetchone()[0]
        if receipts != counts.get("delivered", 0):
            raise MissionError("Shadow delivery history is incomplete. Check the profile backup.", 503)
        more = any(conn.execute(query + " WHERE sequence>? LIMIT 1", (events.cursor(conn, source),)).fetchone()
                   for source, query in events.HEADERS.items())
        items = []
        # Keep failures visible without letting them crowd out all current receipts.
        for state, limit in (("failed", 5), ("leased", 5), ("pending", 5), ("delivered", BATCH)):
            if not counts.get(state):
                continue
            # Display the most recently delivered receipts, including a
            # successful retry of an older event after a newer batch.
            page = "ORDER BY q.id DESC LIMIT ?"
            params = (OPERATOR, events.CONSUMER, state, limit)
            if state == "delivered":
                page = """AND q.id IN (SELECT outbox_id FROM research_delivery_receipts
                              WHERE consumer=? ORDER BY delivery_id DESC LIMIT ?)
                          ORDER BY r.delivery_id DESC"""
                params = (OPERATOR, events.CONSUMER, state, events.CONSUMER, limit)
            rows = conn.execute("""
                SELECT q.id,q.source,q.version,q.state,q.attempts,q.created_at,q.last_error,r.decision_json,
                       e.action,p.state AS proposal_state,
                       CASE WHEN s.subject IS NOT 'review' THEN m.id END AS public_id
                FROM research_outbox q LEFT JOIN research_delivery_receipts r
                    ON r.outbox_id=q.id AND r.consumer=q.consumer AND r.source=q.source AND r.sequence=q.sequence
                LEFT JOIN research_events e ON q.source='mission' AND e.sequence=q.sequence
                LEFT JOIN research_proposals p ON q.source='proposal' AND p.sequence=q.sequence
                LEFT JOIN research_missions m ON m.id=q.mission_id AND m.owner=?
                LEFT JOIN research_studies s ON s.mission_id=m.id
                WHERE q.consumer=? AND q.state=?
            """ + page, params)
            items.extend(_item(row) for row in rows)
        _require()
        return {"mode": "shadow", "items": items, "has_more": more or events.cursor(conn, "readiness") > 0,
                "clock": shadow_clock.status(conn), "queue_check": shadow_signals.pressure_status(conn),
                **{k: counts.get(k, 0) for k in ("pending", "leased", "failed", "delivered")}}


def _check(conn: sqlite3.Connection, token: str | None) -> None:
    _require()
    check_work_budget()
    if token is not None:
        from forven.research_missions import shadow_clock

        if not shadow_clock.claim_current(conn, token):
            raise MissionError("The scheduled check is no longer current.", 409)


def _sample(token: str | None) -> None:
    """Read files without a writer. Reject a stale scan after another tab commits."""
    from forven.research_missions import shadow_backlog, shadow_readiness

    with get_db_best_effort(timeout_seconds=0.5) as conn:
        conn.execute("BEGIN")
        _check(conn, token)
        revision = conn.execute("PRAGMA data_version").fetchone()[0]
        cursor = events.cursor(conn, "readiness")
        now = policy.now()
        with kv_read_scope(connection=conn):
            pressure = shadow_backlog.sample(conn, now)
        conn.commit()
        readings, after = shadow_readiness.sample(conn, now, after=cursor)
        if not readings and cursor == after and pressure is None and not conn.execute(
            "SELECT 1 FROM research_shadow_pressure LIMIT 1"
        ).fetchone():
            return
        conn.execute("BEGIN IMMEDIATE")
        _check(conn, token)
        if revision != conn.execute("PRAGMA data_version").fetchone()[0]:
            raise MissionError("The profile changed during the check. Refresh before retrying.")
        shadow_signals.record_readiness(conn, readings, now)
        shadow_signals.record_pressure(conn, pressure, now)
        if after != cursor:
            events.advance(conn, "readiness", after)
        _check(conn, token)


@contextmanager
def _drain_write(token: str | None, deadline: float) -> Iterator[sqlite3.Connection]:
    # A competing replay may hold the writer after our claim commits. Wait only
    # for the remaining batch budget, without retrying an already-started write.
    with work_budget(deadline), get_db_immediate(timeout_seconds=remaining_time(_DRAIN_SECONDS)) as conn:
        _check(conn, token)
        yield conn
        _check(conn, token)


def _drain(token: str | None) -> None:
    deadline = time.monotonic() + _DRAIN_SECONDS
    with _drain_write(token, deadline) as conn:
        _reconcile(conn)
    for _ in range(BATCH):
        if time.monotonic() >= deadline:
            break
        with _drain_write(token, deadline) as conn:
            lease = events.claim(conn, policy.now())
        if not lease:
            break
        with _drain_write(token, deadline) as conn:
            events.deliver(conn, lease, policy.now(), _decide)


def _run(token: str | None) -> None:
    _require()
    with _errors():
        # A missing input or changed snapshot must not starve unrelated receipts.
        try:
            with work_budget(time.monotonic() + 5):
                _sample(token)
        finally:
            _drain(token)


def scheduled_replay(token: str) -> None:
    """Only the current owner of a scheduled slot can make scheduled writes."""
    if not token:
        raise MissionError("A scheduled check requires a current claim.")
    _run(token)


def replay() -> dict:
    """A deliberate operator check does not acquire or renew a scheduled slot."""
    _run(None)
    return status()
