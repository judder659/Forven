"""One offline declaration receipt per revision. No provider selection or implicit retries."""

from __future__ import annotations

from datetime import datetime
import json
import sqlite3

from forven import agent_billing, billing_guard, cost_pricing
from forven.agent_context import BillingHold
from forven.agents.execution_state import record_response
from forven.db import get_db_immediate, kv_read_scope
from forven.research_missions import authority, dispatch, ledger, policy, repository as repo
from forven.research_missions.models import Blocked, MissionError
from forven.work_budget import check_work_budget, remaining_time


def _call_key(experiment: sqlite3.Row) -> str:
    return f"{experiment['id']}/declaration/1"


def _request(experiment: sqlite3.Row) -> str:
    return repo.digest({
        "experiment": experiment["id"], "scope": experiment["scope_digest"], "plan": experiment["plan_digest"],
        "provider": ledger.ROUTE, "model": ledger.MODEL,
    })


def _existing(conn: sqlite3.Connection, experiment: sqlite3.Row) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM research_reservations WHERE mission_id=? AND call_key=? AND state<>'released'",
        (experiment["mission_id"], _call_key(experiment)),
    ).fetchone()


def require_verified(conn: sqlite3.Connection, experiment: sqlite3.Row) -> None:
    row = _existing(conn, experiment)
    if (not row or row["state"] != "settled" or row["request_digest"] != _request(experiment)
            or row["route"] != ledger.ROUTE or not row["provider_receipt_json"]
            or row["receipt_digest"] != repo.digest(json.loads(row["provider_receipt_json"]))
            or row["settled_tokens"] != ledger.FIXTURE_TOKENS or row["settled_microusd"] != 0):
        raise Blocked("usage_review", "A confirmed usage receipt for this exact declaration is required.")


def admit(conn: sqlite3.Connection, mission: sqlite3.Row, experiment: sqlite3.Row) -> None:
    """An existing verified request costs no new allowance after a restart."""
    ledger.check_receipts(conn, mission["id"])
    if conn.execute(
        "SELECT 1 FROM research_reservations WHERE mission_id=? AND state IN ('reserved','dispatched')",
        (mission["id"],),
    ).fetchone():
        raise Blocked("usage_review", "A previous request still needs a provider receipt.")
    prior = _existing(conn, experiment)
    if prior:
        require_verified(conn, experiment)
    elif cost_pricing.resolve_rate(ledger.ROUTE, ledger.MODEL) != (0.0, 0.0):
        raise Blocked("price_unavailable", "The verified free rate for the offline adapter is unavailable.")
    ledger.check_capacity(
        conn, mission, tokens=0 if prior else ledger.FIXTURE_TOKENS, experiments=int(not experiment["consumed_at"]),
    )


def _check_mandate_cost(conn: sqlite3.Connection, mission: sqlite3.Row, timestamp: str) -> None:
    if mission["initiator"] != "operator":
        from forven.research_missions import research_policy

        try:
            current = research_policy.status(conn)
            if current["effective_mode"] != mission["initiator"]:
                raise MissionError("The grant no longer permits this comparison.")
            # Its own fixture ceiling is already included in grant usage.
            research_policy._check_limits(conn, datetime.fromisoformat(timestamp), current["grant"], 0)
        except MissionError as exc:
            raise Blocked("usage_review", str(exc)) from exc


def _allocate(
    conn: sqlite3.Connection, mission: sqlite3.Row, *, task_id: int, call_key: str, request_digest: str,
    tokens: int, micros: int, timestamp: str, agent: str = dispatch.AGENT, model: str = ledger.MODEL,
    provider: str = ledger.ROUTE,
) -> agent_billing.Call:
    """The adapter supplies the bound. Neither API commands nor prompts can set a price."""
    if not conn.in_transaction:
        raise RuntimeError("A reservation needs the mission writer transaction.")
    _check_mandate_cost(conn, mission, timestamp)
    ledger.check_capacity(conn, mission, tokens=tokens, micros=micros)
    try:
        with kv_read_scope(connection=conn):
            cap = billing_guard.get_daily_cost_cap()
        agent_billing.require_call_capacity(conn, datetime.fromisoformat(timestamp), cap, micros)
    except (BillingHold, TypeError, ValueError) as exc:
        raise Blocked("profile_limit", "Check the profile's daily agent limit and outstanding usage.") from exc
    call = agent_billing.Call(
        repo.new_id(), task_id, agent, provider, model, timestamp, micros, cap > 0,
    )
    conn.execute(
        """INSERT INTO agent_call_reservations
           (id,task_id,agent_id,provider,model_id,requested_at,max_cost_microusd,capped,state,updated_at)
           VALUES (?,?,?,?,?,?,?,?,'pending',?)""",
        (call.id, task_id, call.agent_id, call.provider, call.model_id, timestamp, micros, int(call.capped), timestamp),
    )
    conn.execute(
        """INSERT INTO research_reservations
           (id,mission_id,task_id,call_key,route,price_basis,request_digest,max_tokens,max_cost_microusd,
            state,requested_at) VALUES(?,?,?,?,?,?,?,?,?,'reserved',?)""",
        (call.id, mission["id"], task_id, call_key, call.provider, call.model_id, request_digest, tokens,
         micros, timestamp),
    )
    repo.event(conn, mission["id"], "usage_reserved", timestamp, payload={
        "receipt_id": call.id, "task_id": task_id, "max_tokens": tokens, "max_cost_microusd": micros,
    })
    return call


def _offline_response(call_id: str, request_digest: str, *, timeout: float) -> dict:
    """In-process test double with fixed prices, no tools, transport, streaming or retries."""
    if timeout <= 0:
        raise TimeoutError
    return {
        "id": call_id, "request_digest": request_digest,
        "input_tokens": ledger.FIXTURE_INPUT, "output_tokens": ledger.FIXTURE_OUTPUT, "cost_microusd": 0,
    }


def _authorize_send(lease: authority.Lease, call: agent_billing.Call) -> None:
    """A stop between allocation and dispatch releases a proven unsent reservation."""
    from forven.research_missions import overlap_study

    with overlap_study.verified_writer(lease.mission_id) as conn:
        now = policy.now()
        mission, experiment = authority.check(conn, lease, now, reservation_id=call.id)
        _check_mandate_cost(conn, mission, now)
        reserved = _existing(conn, experiment)
        if (not reserved or reserved["id"] != call.id or reserved["task_id"] != lease.task_id
                or reserved["request_digest"] != _request(experiment) or reserved["max_cost_microusd"] != 0
                or reserved["max_tokens"] != ledger.FIXTURE_TOKENS
                or cost_pricing.resolve_rate(call.provider, call.model_id) != (0.0, 0.0)):
            raise Blocked("price_unavailable", "The offline reservation or its verified free rate changed.")
        check_work_budget()
        ledger.dispatch_reserved(conn, call.id, now)


def confirm(lease: authority.Lease) -> None:
    """Commit ownership before contact. Preserve a received answer even if settlement is interrupted."""
    with get_db_immediate() as conn:
        now = policy.now()
        mission, experiment = authority.check(conn, lease, now)
        admit(conn, mission, experiment)
        if _existing(conn, experiment):
            return
        digest = _request(experiment)
        check_work_budget()
        call = _allocate(
            conn, mission, task_id=lease.task_id, call_key=_call_key(experiment), request_digest=digest,
            tokens=ledger.FIXTURE_TOKENS, micros=0, timestamp=now,
        )
    # A crash here leaves a proven unsent reservation. The stop/recovery
    # transition releases it in the same transaction as the attempt.
    _authorize_send(lease, call)
    try:
        usage = _offline_response(call.id, digest, timeout=remaining_time(5.0))
        if not isinstance(usage, dict) or not usage:
            raise BillingHold("Missing provider receipt")
        with get_db_immediate() as conn:
            ledger.save_provider_receipt(conn, call.id, usage, policy.now())
        record_response(ledger.ROUTE, ledger.MODEL, usage, call=call)
    except Exception as exc:
        with get_db_immediate() as conn:
            ledger.held(conn, call.id, "unconfirmed_request", policy.now())
        raise Blocked("usage_review", "Check the provider receipt. Automatic retry is disabled.") from exc


def reconcile(conn: sqlite3.Connection, mission_id: str, receipt_id: str, timestamp: str) -> str:
    """Only replay an independently saved, matching receipt. Never let a user assert a charge."""
    row = conn.execute(
        "SELECT * FROM research_reservations WHERE id=? AND mission_id=?", (receipt_id, mission_id),
    ).fetchone()
    if not row:
        raise MissionError("Receipt not found for this mission.", 404)
    if row["state"] != "held" or not row["provider_receipt_json"]:
        raise MissionError("No matching held provider receipt is available. The allowance remains unchanged.")
    call, _ = agent_billing._journal_call(conn, receipt_id)
    return ledger.settle(
        conn, call.id, json.loads(row["provider_receipt_json"]), timestamp,
        lambda incoming, outgoing, cost: agent_billing.write_call_receipt(
            conn, call, incoming, outgoing, cost, cost,
        ),
    )
