"""Mission settlement within the profile writer, independent of runtime and dispatch.

The caller supplies the charge writer and a fresh check for shadow capture.
Always retain the mission event, even when capture is disabled.
"""

from collections.abc import Callable
import json
import sqlite3

from forven.research_missions.events import record
from forven.research_missions.journal import digest, encode


ROUTE = "local_fixture"
MODEL = "directed-rule-v1"
FIXTURE_INPUT = 12
FIXTURE_OUTPUT = 4
FIXTURE_TOKENS = FIXTURE_INPUT + FIXTURE_OUTPUT
SKEPTIC_ROUTE = ("local_skeptic", "qwen3-8b-q4_k_m-b13810-v1")
SKEPTIC_INPUT, SKEPTIC_OUTPUT = 3072, 192
OAUTH_REHEARSAL = ("openai_oauth_rehearsal", "gpt-6.2-sol")
MISSION_PROVIDERS = frozenset({ROUTE, SKEPTIC_ROUTE[0], OAUTH_REHEARSAL[0]})


def estimated_microusd(incoming: int, outgoing: int) -> int:
    """Frozen reference rates of 2 and 10 micro-USD per token."""
    return 2 * incoming + 10 * outgoing


def held(
    conn: sqlite3.Connection, call_id: str, reason: str, timestamp: str, shadow_enabled: Callable[[], bool],
) -> None:
    changed = conn.execute(
        """UPDATE research_reservations SET state='held',reason=?
           WHERE id=? AND state='dispatched' RETURNING mission_id""", (reason, call_id),
    ).fetchone()
    if changed:
        conn.execute(
            "UPDATE agent_call_reservations SET state='held',reason=?,updated_at=? WHERE id=? AND state='pending'",
            (reason, timestamp, call_id),
        )
        record(conn, changed["mission_id"], "usage_held", timestamp, shadow_enabled=shadow_enabled,
               reason=reason, payload={"receipt_id": call_id})


def settle(
    conn: sqlite3.Connection, call_id: str, usage: dict, timestamp: str,
    record_charge: Callable[[int, int, float], None], shadow_enabled: Callable[[], bool],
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
        held(conn, call_id, "missing_usage", timestamp, shadow_enabled)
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
            held(conn, call_id, "conflicting_usage", timestamp, shadow_enabled)
            conn.execute("UPDATE research_reservations SET state='conflict',reason='conflicting_usage' WHERE id=?", (call_id,))
            # A disputed confirmed amount must also stop further profile-level
            # paid requests. Keep the original charge, never replace or double it.
            conn.execute(
                """UPDATE agent_call_reservations SET state='unverified',reason='conflicting_usage',updated_at=?
                   WHERE id=? AND state='settled'""", (timestamp, call_id),
            )
            record(conn, mission_id, "usage_conflict", timestamp, shadow_enabled=shadow_enabled,
                   payload={"receipt_id": call_id})
        return "Usage differs from the stored provider receipt."
    if row["state"] in {"settled", "overrun", "conflict"}:
        if row["state"] == "settled" and row["receipt_digest"] == digest(usage) and row["profile_state"] == "settled":
            return ""
        return "The receipt is disputed or exceeded its reservation."
    if row["profile_state"] not in {"pending", "held"}:
        return "The profile and mission receipts disagree."
    route = (row["route"], row["price_basis"])
    if route == OAUTH_REHEARSAL and micros != estimated_microusd(incoming, outgoing):
        held(conn, call_id, "conflicting_usage", timestamp, shadow_enabled)
        return "The subscription estimate differs from the frozen reference rates."
    split_overrun = (route in (SKEPTIC_ROUTE, OAUTH_REHEARSAL)
                     and (incoming > SKEPTIC_INPUT or outgoing > SKEPTIC_OUTPUT))
    overrun = micros > row["max_cost_microusd"] or incoming + outgoing > row["max_tokens"] or split_overrun
    state = "overrun" if overrun else "settled"
    reason = "provider_exceeded_maximum" if overrun else None
    record_charge(incoming, outgoing, micros / 1_000_000)
    conn.execute(
        """UPDATE research_reservations SET state=?,reason=?,settled_tokens=?,settled_microusd=?,
               receipt_digest=?,provenance=?,settled_at=? WHERE id=?""",
        (state, reason, incoming + outgoing, micros, digest(usage),
         "subscription_estimate" if route == OAUTH_REHEARSAL else
         "verified_free" if micros == 0 and row["max_cost_microusd"] == 0 else "reported", timestamp, call_id),
    )
    conn.execute(
        "UPDATE agent_call_reservations SET state=?,reason=?,updated_at=? WHERE id=?",
        (state, reason, timestamp, call_id),
    )
    record(conn, mission_id, "usage_" + state, timestamp, reason=reason, shadow_enabled=shadow_enabled,
          payload={"receipt_id": call_id, "tokens": incoming + outgoing, "cost_microusd": micros,
                   "window": row["requested_at"][:10]})
    return "Actual usage exceeded its reservation. Review the receipt." if overrun else ""
