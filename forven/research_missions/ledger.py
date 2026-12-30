"""Mission allocation against an existing profile call. All writes use the caller's transaction."""

from __future__ import annotations

from collections.abc import Callable
import json
import sqlite3

from forven.research_missions.models import Blocked
from forven.research_missions.repository import digest, encode, event


ROUTE = "local_fixture"
MODEL = "directed-rule-v1"
FIXTURE_INPUT = 12
FIXTURE_OUTPUT = 4
FIXTURE_TOKENS = FIXTURE_INPUT + FIXTURE_OUTPUT
SKEPTIC_ROUTE = ("local_skeptic", "qwen3-8b-q4_k_m-b13810-v1")
SKEPTIC_INPUT, SKEPTIC_OUTPUT = 3072, 192
MISSION_PROVIDERS = frozenset({ROUTE, SKEPTIC_ROUTE[0]})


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
    changed = conn.execute(
        """UPDATE research_reservations SET state='held',reason=?
           WHERE id=? AND state='dispatched' RETURNING mission_id""", (reason, call_id),
    ).fetchone()
    if changed:
        conn.execute(
            "UPDATE agent_call_reservations SET state='held',reason=?,updated_at=? WHERE id=? AND state='pending'",
            (reason, timestamp, call_id),
        )
        event(conn, changed["mission_id"], "usage_held", timestamp, reason=reason, payload={"receipt_id": call_id})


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
    """Settle against the original signed-off maximum, even after a stop, expiry or midnight.

    Return a hold message instead of throwing inside the transaction so the disputed
    state and receipts survive. The profile ledger supplies the unique charge writer.
    """
    row = conn.execute(
        """SELECT r.*, c.state AS profile_state FROM research_reservations r
           JOIN agent_call_reservations c ON c.id=r.id AND c.task_id=r.task_id AND c.provider=r.route
             AND c.max_cost_microusd=r.max_cost_microusd AND c.requested_at=r.requested_at
             AND c.model_id=r.price_basis
           JOIN research_attempts a ON a.mission_id=r.mission_id AND a.task_id=r.task_id AND a.role=c.agent_id
           WHERE r.id=?""", (call_id,),
    ).fetchone()
    if not row or row["state"] in {"released", "reserved"}:
        return "No dispatched call matches the usage receipt."
    mission_id = row["mission_id"]
    trusted = json.loads(row["provider_receipt_json"]) if row["provider_receipt_json"] else None
    if (not trusted or not usage) and row["state"] in {"dispatched", "held"}:
        held(conn, call_id, "missing_usage", timestamp)
        return "Complete usage has not been received."
    if not isinstance(usage, dict):
        usage = {}
    incoming, outgoing, micros = (usage.get(k) for k in ("input_tokens", "output_tokens", "cost_microusd"))
    if (
        usage.get("id") != call_id
        or usage.get("request_digest") != row["request_digest"]
        or any(type(n) is not int or n < 0 or n > 1_000_000_000_000 for n in (incoming, outgoing, micros))
        or type(usage.get("total_tokens", 0)) is not int
        or usage.get("total_tokens", incoming + outgoing) != incoming + outgoing
        or usage != trusted or encode(usage) != encode(trusted)
    ):
        if row["state"] != "conflict":
            held(conn, call_id, "conflicting_usage", timestamp)
            conn.execute("UPDATE research_reservations SET state='conflict',reason='conflicting_usage' WHERE id=?", (call_id,))
            # A disputed confirmed amount must also stop further profile-level
            # paid requests. Keep the original charge, never replace or double it.
            conn.execute(
                """UPDATE agent_call_reservations SET state='unverified',reason='conflicting_usage',updated_at=?
                   WHERE id=? AND state='settled'""", (timestamp, call_id),
            )
            event(conn, mission_id, "usage_conflict", timestamp, payload={"receipt_id": call_id})
        return "Usage differs from the stored provider receipt."
    if row["state"] in {"settled", "overrun", "conflict"}:
        if row["state"] == "settled" and row["receipt_digest"] == digest(usage) and row["profile_state"] == "settled":
            return ""
        return "The receipt is disputed or exceeded its reservation."
    if row["profile_state"] not in {"pending", "held"}:
        return "The profile and mission receipts disagree."
    split_overrun = ((row["route"], row["price_basis"]) == SKEPTIC_ROUTE
                     and (incoming > SKEPTIC_INPUT or outgoing > SKEPTIC_OUTPUT))
    overrun = micros > row["max_cost_microusd"] or incoming + outgoing > row["max_tokens"] or split_overrun
    state = "overrun" if overrun else "settled"
    reason = "provider_exceeded_maximum" if overrun else None
    record_charge(incoming, outgoing, micros / 1_000_000)
    conn.execute(
        """UPDATE research_reservations SET state=?,reason=?,settled_tokens=?,settled_microusd=?,
               receipt_digest=?,provenance=?,settled_at=? WHERE id=?""",
        (state, reason, incoming + outgoing, micros, digest(usage),
         "verified_free" if micros == 0 and row["max_cost_microusd"] == 0 else "reported", timestamp, call_id),
    )
    conn.execute(
        "UPDATE agent_call_reservations SET state=?,reason=?,updated_at=? WHERE id=?",
        (state, reason, timestamp, call_id),
    )
    event(conn, mission_id, "usage_" + state, timestamp, reason=reason,
          payload={"receipt_id": call_id, "tokens": incoming + outgoing, "cost_microusd": micros,
                   "window": row["requested_at"][:10]})
    return "Actual usage exceeded its reservation. Review the receipt." if overrun else ""
