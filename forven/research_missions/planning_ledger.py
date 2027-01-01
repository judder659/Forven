"""Planning receipt transitions shared by the profile and research budgets.

No route selection, authorization or provider calls belong in settlement.
The caller supplies the transaction, timestamp and profile charge writer.
"""

from collections.abc import Callable
import sqlite3

from forven.research_missions import journal
from forven.research_missions.models import MissionError
from forven.work_budget import check_work_budget


PROVIDER = "planning_fixture"
PRICE = "recording-v1"  # The recording adapter charges one simulated micro-USD per token.
MAX_AMOUNT = 1_000_000_000


def check_disputes(conn: sqlite3.Connection) -> None:
    if conn.execute("SELECT 1 FROM research_planning_disputes LIMIT 1").fetchone():
        raise MissionError("A planning receipt is disputed. New research is on hold.")


def disputed(conn: sqlite3.Connection, call_id: str) -> bool:
    return bool(conn.execute("SELECT 1 FROM research_planning_disputes WHERE call_id=?", (call_id,)).fetchone())


def check_integrity(conn: sqlite3.Connection) -> None:
    """Allow inspection, reconciliation and release of unsent work during a dispute."""
    error = "The planning and profile receipts disagree. Reconcile them before planning."
    bad = conn.execute("""
        SELECT 1 FROM research_planning_calls r
        LEFT JOIN agent_call_reservations c ON c.id=r.id
        LEFT JOIN agent_model_calls m ON m.id=r.id
        LEFT JOIN research_planning_disputes d ON d.call_id=r.id
        WHERE c.id IS NULL OR c.agent_id<>'research-planner' OR c.task_id<>0 OR c.provider<>?
           OR c.capped<>1 OR c.model_id<>r.route_id OR c.max_cost_microusd IS NOT r.max_microusd
           OR r.requested_at<>c.requested_at OR r.price_version<>? OR r.max_tokens<>r.max_microusd
           OR ((c.state<>CASE WHEN r.state IN ('reserved','dispatched') THEN 'pending' ELSE r.state END
                OR c.reason IS NOT r.reason)
               AND NOT (d.call_id IS NOT NULL AND c.state='unverified' AND c.reason IS 'conflicting_usage'))
           OR (r.receipt_digest IS NOT NULL)<>(m.id IS NOT NULL)
           OR (m.id IS NOT NULL AND (m.task_id<>0 OR m.agent_id<>c.agent_id OR m.provider<>c.provider
               OR m.model_id<>c.model_id OR m.created_at<>r.requested_at
               OR typeof(m.input_tokens)<>'integer' OR typeof(m.output_tokens)<>'integer'
               OR m.input_tokens+m.output_tokens<>r.settled_tokens
               OR r.settled_tokens<>r.settled_microusd OR m.cost_usd IS NOT r.settled_microusd/1000000.0
               OR m.estimated_cost_usd IS NOT m.cost_usd))
        UNION ALL SELECT 1 FROM agent_call_reservations c WHERE c.provider=?
          AND NOT EXISTS (SELECT 1 FROM research_planning_calls r WHERE r.id=c.id)
        UNION ALL SELECT 1 FROM agent_model_calls m WHERE m.provider=?
          AND NOT EXISTS (SELECT 1 FROM research_planning_calls r WHERE r.id=m.id) LIMIT 1
    """, (PROVIDER, PRICE, PROVIDER, PROVIDER)).fetchone()
    if bad:
        raise MissionError(error)
    # The immutable digest binds the exact input/output split as well as the
    # request. A move between the two columns leaves both totals unchanged.
    for receipt in conn.execute("""
        SELECT r.id,r.request_digest,m.input_tokens,m.output_tokens,r.receipt_digest
        FROM research_planning_calls r JOIN agent_model_calls m ON m.id=r.id
    """):
        check_work_budget()
        fields = {key: receipt[key] for key in ("id", "request_digest", "input_tokens", "output_tokens")}
        if journal.digest(fields) != receipt["receipt_digest"]:
            raise MissionError(error)


def profile_hold(conn: sqlite3.Connection) -> bool:
    """Read the same durable disputes on every UTC day, including pre-upgrade disputes."""
    try:
        check_disputes(conn)
        if not conn.execute("SELECT 1 FROM research_planning_calls LIMIT 1").fetchone():
            return False
        check_integrity(conn)
    except MissionError:
        return True
    return bool(conn.execute("""
        SELECT 1 FROM research_planning_calls WHERE state IN ('dispatched','held','overrun') LIMIT 1
    """).fetchone())


def require_writer(conn: sqlite3.Connection) -> None:
    if not conn.in_transaction:
        raise RuntimeError("Use a planning writer transaction.")


def record(conn: sqlite3.Connection, call_id: str) -> sqlite3.Row:
    require_writer(conn)
    row = conn.execute("SELECT * FROM research_planning_calls WHERE id=?", (call_id,)).fetchone()
    if not row:
        raise MissionError("Unknown planning attempt.")
    return row


def _finish(
    conn: sqlite3.Connection, call_id: str, now: str, state: str, reason: str | None,
    tokens: int | None = None, digest: str | None = None,
) -> None:
    conn.execute("""
        UPDATE research_planning_calls SET state=?,reason=?,settled_tokens=?,settled_microusd=?,receipt_digest=?
        WHERE id=?
    """, (state, reason, tokens, tokens, digest, call_id))
    conn.execute("UPDATE agent_call_reservations SET state=?,reason=?,updated_at=? WHERE id=?",
                 (state, reason, now, call_id))


def release(conn: sqlite3.Connection, call_id: str, now: str) -> None:
    """A stopped grant can release only proven unsent work."""
    row = record(conn, call_id)
    check_integrity(conn)
    if row["state"] != "reserved" or disputed(conn, call_id):
        raise MissionError("Only an unsent attempt can be released.")
    _finish(conn, call_id, now, "released", "unsent")


def reject(conn: sqlite3.Connection, call_id: str, now: str) -> str:
    """The recording fake explicitly rejected the request without accepting any input."""
    row = record(conn, call_id)
    check_integrity(conn)
    if row["receipt_digest"]:
        return _dispute(conn, call_id, now, journal.digest({"id": call_id, "reason": "rejected"}))
    if row["state"] == "released" and row["reason"] == "rejected":
        return "held" if disputed(conn, call_id) else "released"
    if row["state"] != "dispatched":
        raise MissionError("No sent attempt matches this rejection.")
    _finish(conn, call_id, now, "released", "rejected")
    return "released"


def _dispute(conn: sqlite3.Connection, call_id: str, now: str, digest: str | None) -> str:
    """Preserve the first contradiction and the original charge in one transaction."""
    conn.execute("""
        INSERT INTO research_planning_disputes(call_id,detected_at,conflicting_digest)
        SELECT ?,?,? WHERE NOT EXISTS (SELECT 1 FROM research_planning_disputes WHERE call_id=?)
    """, (call_id, now, digest, call_id))
    conn.execute("""
        UPDATE agent_call_reservations SET state='unverified',reason='conflicting_usage',updated_at=?
        WHERE id=? AND state<>'unverified'
    """, (now, call_id))
    # A raised exception here would roll back the hold and permit a fallback.
    return "held"


def settle(
    conn: sqlite3.Connection, call_id: str, receipt: dict | None, now: str,
    record_charge: Callable[[int, int, float], None],
) -> str:
    """Apply a matching fake receipt once, even across grant changes or midnight."""
    row = record(conn, call_id)
    check_integrity(conn)
    incoming, outgoing = ((receipt.get(k) for k in ("input_tokens", "output_tokens"))
                          if isinstance(receipt, dict) else (None, None))
    valid = (isinstance(receipt, dict) and set(receipt) == {"id", "request_digest", "input_tokens", "output_tokens"}
             and receipt["id"] == call_id and receipt["request_digest"] == row["request_digest"]
             and all(type(n) is int and 0 <= n <= MAX_AMOUNT for n in (incoming, outgoing)) and incoming + outgoing > 0)
    if row["state"] in ("released", "reserved"):
        if valid:
            return _dispute(conn, call_id, now, journal.digest(receipt))
        raise MissionError("No sent attempt matches this receipt.")
    if row["receipt_digest"]:
        if not valid or row["receipt_digest"] != journal.digest(receipt):
            return _dispute(conn, call_id, now, journal.digest(receipt) if valid else None)
        return row["state"]
    if not valid:
        _finish(conn, call_id, now, "held", "missing_usage" if not receipt else "conflicting_usage")
        return "held"
    tokens = incoming + outgoing
    state = "overrun" if tokens > row["max_tokens"] else "settled"
    cost = tokens / 1_000_000
    record_charge(incoming, outgoing, cost)
    _finish(conn, call_id, now, state, "overrun" if state == "overrun" else None, tokens, journal.digest(receipt))
    return state
