"""Mission allocation against an existing profile call. All writes use the caller's transaction."""

from __future__ import annotations

from collections.abc import Callable
import sqlite3

from forven.research_missions import mission_receipts, policy
from forven.research_missions.mission_receipts import (
    FIXTURE_INPUT as FIXTURE_INPUT, FIXTURE_OUTPUT as FIXTURE_OUTPUT, FIXTURE_TOKENS as FIXTURE_TOKENS,
    MISSION_PROVIDERS as MISSION_PROVIDERS, MODEL as MODEL, ROUTE as ROUTE, SKEPTIC_INPUT as SKEPTIC_INPUT,
    SKEPTIC_OUTPUT as SKEPTIC_OUTPUT, SKEPTIC_ROUTE as SKEPTIC_ROUTE,
)
from forven.research_missions.models import Blocked
from forven.research_missions.repository import encode, event


def totals(conn: sqlite3.Connection, mission_id: str) -> dict[str, int]:
    """Never use a missing charge as a settled zero. Show outstanding maxima separately."""
    row = conn.execute(
        """SELECT COALESCE(SUM(settled_tokens),0) tokens, COALESCE(SUM(settled_microusd),0) cost_microusd,
                  COALESCE(SUM(CASE WHEN state IN ('reserved','dispatched','held','conflict')
                      THEN max(0,max_tokens-COALESCE(settled_tokens,0)) ELSE 0 END),0) pending_tokens,
                  COALESCE(SUM(CASE WHEN state IN ('reserved','dispatched','held','conflict')
                      THEN max(0,max_cost_microusd-COALESCE(settled_microusd,0)) ELSE 0 END),0) pending_microusd
           FROM research_reservations WHERE mission_id=?""", (mission_id,),
    ).fetchone()
    count = conn.execute(
        "SELECT COUNT(*) FROM research_experiments WHERE mission_id=? AND consumed_at IS NOT NULL",
        (mission_id,),
    ).fetchone()[0]
    return {**dict(row), "experiments": count}


def check_capacity(
    conn: sqlite3.Connection, mission: sqlite3.Row, *, tokens: int = 0, micros: int = 0, experiments: int = 0,
) -> None:
    if any(type(n) is not int or n < 0 for n in (tokens, micros, experiments)):
        raise Blocked("invalid_bound", "No verified maximum is available for this request.")
    usage = totals(conn, mission["id"])
    if usage["tokens"] + usage["pending_tokens"] + tokens > mission["max_tokens"]:
        raise Blocked("token_limit", "The combined input and output token limit would be exceeded.")
    if usage["cost_microusd"] + usage["pending_microusd"] + micros > mission["max_cost_microusd"]:
        raise Blocked("cost_limit", "The remaining mission allowance cannot cover this request.")
    if usage["experiments"] + experiments > mission["max_experiments"]:
        raise Blocked("experiment_limit", "No experiment remains for another revision.")


def check_receipts(conn: sqlite3.Connection, mission_id: str) -> None:
    bad = conn.execute(
        """SELECT 1 FROM research_reservations r
           LEFT JOIN agent_call_reservations c ON c.id=r.id
           LEFT JOIN research_attempts a ON a.mission_id=r.mission_id AND a.task_id=r.task_id
           LEFT JOIN agent_model_calls m ON m.id=r.id
           WHERE r.mission_id=? AND (
               r.state IN ('conflict','overrun','held') OR c.id IS NULL OR r.task_id<>c.task_id
               OR (r.state IN ('reserved','dispatched') AND c.state IS NOT 'pending')
               OR (r.state='released' AND c.state IS NOT 'released')
               OR (r.state<>'settled' AND m.id IS NOT NULL)
               OR a.id IS NULL OR a.role IS NOT c.agent_id
               OR r.route<>c.provider OR r.price_basis<>c.model_id OR r.requested_at<>c.requested_at
               OR r.max_cost_microusd IS NOT c.max_cost_microusd
               OR (r.state='settled' AND (c.state<>'settled' OR m.id IS NULL OR m.task_id<>c.task_id
                   OR m.agent_id<>c.agent_id OR m.provider<>c.provider OR m.model_id<>c.model_id
                   OR m.created_at<>c.requested_at OR r.settled_tokens IS NOT m.input_tokens+m.output_tokens
                   OR CASE WHEN json_valid(r.provider_receipt_json) THEN
                       json_extract(r.provider_receipt_json,'$.input_tokens') IS NOT m.input_tokens OR
                       json_extract(r.provider_receipt_json,'$.output_tokens') IS NOT m.output_tokens
                       ELSE 1 END
                   OR r.settled_microusd IS NOT ROUND(m.cost_usd*1000000)))
           ) LIMIT 1""", (mission_id,),
    ).fetchone()
    if bad:
        raise Blocked("usage_review", "Reconcile the outstanding or conflicting provider receipt before continuing.")


def dispatch_reserved(conn: sqlite3.Connection, call_id: str, timestamp: str) -> None:
    row = conn.execute(
        """UPDATE research_reservations SET state='dispatched',dispatched_at=?
           WHERE id=? AND state='reserved' AND dispatched_at IS NULL AND EXISTS (
               SELECT 1 FROM agent_call_reservations c WHERE c.id=? AND c.state='pending'
           ) RETURNING mission_id,task_id""", (timestamp, call_id, call_id),
    ).fetchone()
    if not row:
        raise Blocked("usage_review", "The provider request is no longer reserved.")
    event(conn, row["mission_id"], "usage_dispatched", timestamp,
          payload={"receipt_id": call_id, "task_id": row["task_id"]})


def release_unsent(conn: sqlite3.Connection, call_id: str, timestamp: str) -> None:
    """The absence of a committed send marker is the only automatic release proof."""
    row = conn.execute(
        """UPDATE research_reservations SET state='released',reason='not_dispatched'
           WHERE id=? AND state='reserved' AND dispatched_at IS NULL AND provider_receipt_json IS NULL
           RETURNING mission_id""", (call_id,),
    ).fetchone()
    if row:
        if not conn.execute(
            """UPDATE agent_call_reservations SET state='released',reason='not_dispatched',updated_at=?
               WHERE id=? AND state='pending'""", (timestamp, call_id),
        ).rowcount:
            raise Blocked("usage_review", "The profile and mission reservations disagree.")
        event(conn, row["mission_id"], "usage_released", timestamp, payload={"receipt_id": call_id})


def held(conn: sqlite3.Connection, call_id: str, reason: str, timestamp: str) -> None:
    mission_receipts.held(conn, call_id, reason, timestamp, policy.shadow_enabled)


def save_provider_receipt(conn: sqlite3.Connection, call_id: str, usage: dict, timestamp: str) -> None:
    """Only the in-process adapter may supply a receipt. No public endpoint accepts usage."""
    fields = {"id", "request_digest", "input_tokens", "output_tokens", "cost_microusd", "total_tokens"}
    if not isinstance(usage, dict) or set(usage) - fields or len(encode(usage)) > 1024:
        raise Blocked("usage_review", "A bounded usage receipt is required.")
    saved = conn.execute(
        """UPDATE research_reservations SET provider_receipt_json=?
           WHERE id=? AND state IN ('dispatched','held') AND provider_receipt_json IS NULL
           RETURNING mission_id,state""",
        (encode(usage), call_id),
    ).fetchone()
    if not saved:
        prior = conn.execute(
            "SELECT provider_receipt_json FROM research_reservations WHERE id=?", (call_id,),
        ).fetchone()
        if not prior or prior[0] != encode(usage):
            raise Blocked("usage_review", "The provider returned conflicting receipts.")
    elif saved["state"] == "held":
        # Reconciliation just became available. A stopped mission's version
        # stays fixed, so wake cursor-based readers in the same transaction.
        event(conn, saved["mission_id"], "late_receipt_saved", timestamp, payload={"receipt_id": call_id})


def settle(
    conn: sqlite3.Connection, call_id: str, usage: dict, timestamp: str,
    record_charge: Callable[[int, int, float], None],
) -> str:
    return mission_receipts.settle(conn, call_id, usage, timestamp, record_charge, policy.shadow_enabled)
