"""Phase 4 planning on a disposable profile. No transport or credential adapter.

A selection is a preference, never proof of access or price. Only a recording
adapter can supply the short-lived route evidence used in these rehearsals.
All amounts are simulated micro-USD. The profile journal and the planning
allocation share one call ID. A mission must never inherit this charge.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import math
import re
import sqlite3
from typing import Literal

from pydantic import Field, model_validator

from forven import agent_billing, billing_guard, db, model_routing, model_selection
from forven.research_missions import authority_schema
from forven.agent_context import BillingHold
from forven.research_missions import policy, repository as repo
from forven.research_missions.models import MissionError, Request
from forven.research_missions import planning_ledger
from forven.research_missions.planning_ledger import (
    MAX_AMOUNT as _MAX, PRICE as _PRICE, PROVIDER as _PROVIDER, disputed as disputed, profile_hold as profile_hold,
)

install_schema = authority_schema.install_planning
_PAIR = r"^[a-z0-9-]{1,40}:[A-Za-z0-9_./:-]{1,160}$"


class Plan(Request):
    """Server-owned planning task. No model input, user prose or provider response is persisted."""

    decision_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    version: int = Field(gt=0)
    mode: Literal["assisted", "autonomous"]
    scope: Literal["research", "synthetic", "queue_replay", "paper_gap"]
    source_at: str = Field(min_length=16, max_length=40)
    options: tuple[str, ...] = Field(min_length=2, max_length=8)
    max_tokens: int = Field(gt=0, le=_MAX)
    max_microusd: int = Field(gt=0, le=_MAX)
    local_only: bool = True
    needs_tools: bool = False
    pinned: str | None = Field(default=None, pattern=_PAIR)
    allow_fallback: bool = False

    @model_validator(mode="after")
    def competing(self) -> Plan:
        if (len(set(self.options)) != len(self.options)
                or any(len(v) != 64 or set(v) - set("0123456789abcdef") for v in self.options)):
            raise ValueError("Competing evidence digests must be distinct.")
        return self


class RecordingRoute(Request):
    """Ephemeral fixed evidence from a recording fake, never from a public API."""

    pair: str = Field(pattern=_PAIR)
    destination: Literal["local", "remote"]
    verified_at: str
    access: bool
    remaining_tokens: int | None = Field(ge=0, le=_MAX)
    context: int = Field(gt=0, le=_MAX)
    structured: bool
    tools: bool
    price_version: Literal["recording-v1"] | None


def _time(stamp: str) -> datetime:
    instant = datetime.fromisoformat(stamp)
    if instant.tzinfo is None:
        raise ValueError("An absolute time is required.")
    return instant.astimezone(timezone.utc)


def _now() -> datetime:
    return _time(policy.now())


def usage(conn: sqlite3.Connection, *, since: str | None = None, exclude: str | None = None) -> dict[str, int]:
    """Carry outstanding maxima across UTC windows. Settlements stay on their request day."""
    start = _time(since).isoformat(timespec="microseconds") if since else ""
    record = conn.execute("""
        SELECT coalesce(sum(CASE WHEN open THEN max_microusd ELSE 0 END),0) reserved_microusd,
               coalesce(sum(CASE WHEN open THEN max_tokens ELSE 0 END),0) reserved_tokens,
               coalesce(sum(settled_tokens),0) settled_tokens, coalesce(sum(settled_microusd),0) settled_microusd,
               count(*) attempts, coalesce(sum(attempt>0),0) fallbacks,
               coalesce(sum(state IN ('dispatched','held')),0)
                 + (SELECT count(*) FROM research_planning_disputes) unresolved,
               coalesce(sum(state='overrun'),0) overruns
        FROM (SELECT *,state IN ('reserved','dispatched','held') AS open FROM research_planning_calls
              WHERE id IS NOT ? AND (requested_at>=? OR state IN ('reserved','dispatched','held','overrun')))
    """, (exclude, start)).fetchone()
    return dict(record)


def check_ledger(conn: sqlite3.Connection) -> None:
    """Admission fence. An operator policy change cannot clear a billing dispute."""
    from forven.research_missions import research_policy

    planning_ledger.check_integrity(conn)
    planning_ledger.check_disputes(conn)
    research_policy.check_delegated_receipts(conn)


def history(conn: sqlite3.Connection, *, limit: int = 8) -> list[dict]:
    """Bounded operator summary. No prompts, raw provider names, endpoints or exception text."""
    planning_ledger.check_integrity(conn)
    rows = conn.execute("""
        SELECT id,decision_id,policy_version,requested_at,attempt AS fallback_count,worker_identity,worker_revision,
               route_id,destination,price_version,
               CASE WHEN d.call_id IS NULL THEN state ELSE 'held' END AS state,
               CASE WHEN d.call_id IS NULL THEN reason ELSE 'conflicting_usage' END AS reason,
               max_tokens,max_microusd,settled_tokens,settled_microusd
        FROM research_planning_calls c LEFT JOIN research_planning_disputes d ON d.call_id=c.id
        ORDER BY requested_at DESC,c.rowid DESC LIMIT ?
    """, (min(32, max(limit, 0)),)).fetchall()
    for row in rows:
        if (any(not re.fullmatch(r"[a-f0-9]{32}", row[key]) for key in ("id", "decision_id", "worker_identity"))
                or not re.fullmatch(r"[a-f0-9]{64}", row["route_id"])
                or row["destination"] not in ("local", "remote")
                or row["reason"] not in (None, "rejected", "unsent", "missing_usage", "conflicting_usage", "overrun")
                or _time(row["requested_at"]).isoformat(timespec="microseconds") != row["requested_at"]):
            raise MissionError("The planning history could not be verified.")
    return [dict(row) for row in rows]


def _configured(conn: sqlite3.Connection, agent_id: str) -> tuple[list[str], str, str, int]:
    """Use explicit saved choices only. Never import routing defaults or open an auth profile."""
    agent = conn.execute("""
        SELECT a.enabled,a.model,a.model_id,w.identity,w.revision FROM agents a
        JOIN research_worker_identities w ON w.agent_id=a.id WHERE a.id=?
    """, (agent_id,)).fetchone()
    if not agent or agent[0] != 1:
        raise MissionError("The requested planner is absent or disabled.")
    routing = db.kv_get(model_routing._MODEL_ROUTING_STORAGE_KEY, {})
    provider, model = (str(value or "").strip() for value in (agent[1], agent[2]))

    def explicit_primary() -> tuple[str, str]:
        provider = routing["provider_priority"][0]
        model = routing["default_models"][provider]
        if provider not in model_routing._SUPPORTED_PROVIDERS or not isinstance(model, str) or not model.strip():
            raise MissionError("No explicit primary model is saved.")
        return provider, model

    if agent_id == "brain":
        # Normal Brain calls can fill a partial choice from built-in defaults.
        # The recording must never infer permission for such a substitution.
        if bool(provider) != bool(model) or (provider and provider not in model_routing._SUPPORTED_PROVIDERS):
            raise MissionError("The saved Brain model is incomplete or unsupported.")
        provider, model = model_routing.saved_brain_selection(provider, model, explicit_primary)
    if not provider or not model or provider not in model_routing._SUPPORTED_PROVIDERS:
        raise MissionError("The selected planner has no supported model.")
    chain = routing.get("fallback_chains", {})
    fallbacks = chain.get("agent:" + agent_id, chain.get(provider, []))
    if not isinstance(fallbacks, list) or len(fallbacks) > 8:
        raise MissionError("The saved fallback chain is unavailable.")
    pairs = [provider + ":" + model] + [r["provider"] + ":" + r["model_id"] for r in fallbacks]
    if len(set(pairs)) != len(pairs):
        raise MissionError("The saved route contains a duplicate.")
    return pairs, repo.digest(pairs), agent[3], agent[4]


def _selected(pair: str, now: datetime) -> None:
    provider, model = pair.split(":", 1)
    if provider not in model_routing._SUPPORTED_PROVIDERS:
        raise MissionError("A supported provider is required.")
    if provider not in model_selection.list_connected_providers():
        raise MissionError("The selected provider has no saved connection.")
    if (provider, model) not in model_selection._enabled_model_keys():
        raise MissionError("The model is outside the operator's enabled list.")
    pause = db.kv_get("forven:provider-paused-until:" + provider, 0)
    if type(pause) not in (int, float) or not math.isfinite(pause) or pause > now.timestamp():
        raise MissionError("The provider is paused or its status is unverified.")
    health = db.kv_get("forven:provider-health-runtime", {}).get(provider)
    if health is not None and (health.get("state") != "ok" or health.get("fail_streak") != 0):
        raise MissionError("The selected provider has an unresolved service incident.")


def _check_candidate(plan: Plan, grant: dict, pair: str, proof: RecordingRoute | None, now: datetime) -> None:
    if plan.pinned and plan.pinned != pair:
        raise MissionError("The pinned model is unavailable. No substitution is allowed.")
    if pair not in grant["allowed_models"]:
        raise MissionError("The model is outside this research grant.")
    _selected(pair, now)
    if not proof or not proof.access or not timedelta(0) <= now - _time(proof.verified_at) <= timedelta(minutes=5):
        raise MissionError("Current access to this exact route is unverified.")
    if proof.destination == "local" and not pair.startswith("lmstudio:"):
        raise MissionError("The recording does not establish a local destination.")
    if proof.destination not in grant["destinations"] or (plan.local_only and proof.destination != "local"):
        raise MissionError("The data destination is outside the permitted scope.")
    if proof.remaining_tokens is None or proof.remaining_tokens < plan.max_tokens:
        raise MissionError("Remaining quota is unknown or insufficient.")
    if not proof.structured or (plan.needs_tools and not proof.tools) or proof.context < plan.max_tokens:
        raise MissionError("The route cannot preserve the required evidence, response format or tools.")
    if proof.price_version != _PRICE or plan.max_tokens > plan.max_microusd:
        raise MissionError("No verified price fits the planning ceiling.")


def dry_run(conn: sqlite3.Connection, *, agent_id: str = "brain") -> dict:
    """The operator view never probes providers, reads credentials or simulates a call."""
    view = {"status": "hold", "access": "unverified", "route_id": None, "destination": None, "fallback_count": 0}
    try:
        planning_ledger.check_disputes(conn)
        planning_ledger.check_integrity(conn)
        with db.kv_read_scope(connection=conn):
            pairs, _, _, _ = _configured(conn, agent_id)
            view.update(route_id=repo.digest(pairs[0]), fallback_count=len(pairs) - 1)
            _selected(pairs[0], _now())
            from forven.research_missions import research_policy

            current = research_policy.status(conn)
            grant = current["grant"]
            if current["reason"] or not grant or not grant["planning_daily_microusd"]:
                raise MissionError(current["reason"] or "No planning allowance is active. Only fixed checks are available.")
            if pairs[0] not in grant["allowed_models"]:
                raise MissionError("The selected model is outside the planning grant.")
            if billing_guard.get_daily_cost_cap() <= 0:
                raise MissionError("A profile spending cap is required for metered planning.")
        reason = "Selection is saved. Access, destination, quota and price remain unverified. Planning stays offline."
    except MissionError as exc:
        reason = str(exc)
    except (sqlite3.Error, ValueError, KeyError, TypeError, IndexError, AttributeError, OverflowError):
        reason = "No verified explicit route is available. Check the planner and model selections."
    return {**view, "reason": reason}


def _capacity(conn: sqlite3.Connection, now: datetime, plan: Plan, grant: dict, current: str | None) -> None:
    from forven.research_missions import research_policy

    if not grant["planning_daily_microusd"]:
        raise MissionError("No planning allowance is available. Use deterministic checks only.")
    # One recording planner per profile. A lost response remains outstanding across day and week boundaries.
    if conn.execute("""
        SELECT 1 FROM research_planning_calls WHERE id IS NOT ? AND state NOT IN ('released','settled') LIMIT 1
    """, (current,)).fetchone():
        raise MissionError("Reconcile the outstanding planning attempt before another send.")
    if conn.execute("""
        SELECT 1 FROM agent_call_reservations WHERE state IN ('held','unverified','overrun')
        UNION ALL SELECT 1 FROM research_reservations WHERE state IN ('held','conflict','overrun','dispatched')
        LIMIT 1
    """).fetchone():
        raise MissionError("Reconcile uncertain profile charges before planning.")
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    for window, start in (("daily", midnight), ("weekly", midnight - timedelta(days=now.weekday()))):
        since = start.isoformat(timespec="microseconds")
        spent = usage(conn, since=since, exclude=current)
        missions = research_policy.usage(conn, since=since)
        for unit in ("tokens", "microusd"):
            # The adapter's fixed one-micro rate means both maxima equal max_tokens.
            total = spent["reserved_" + unit] + spent["settled_" + unit] + plan.max_tokens
            if total + missions[unit] > grant[window + "_" + unit]:
                raise MissionError("The shared research grant cannot cover the planning maximum.")
            if window == "daily" and unit == "microusd" and total > grant["planning_daily_microusd"]:
                raise MissionError("The daily planning allowance cannot cover this attempt.")
    cap = billing_guard.get_daily_cost_cap()
    if cap <= 0:
        raise MissionError("A profile spending cap is required for metered planning.")
    if current:
        # Already counted in today's profile projection. A reservation cannot be sent on another UTC day.
        projection = billing_guard._today(conn, now)
        charged = (Decimal(str(round(projection.total, 12))) * 1_000_000).to_integral_value(rounding=ROUND_CEILING)
        available = (Decimal(str(cap)) * 1_000_000).to_integral_value(rounding=ROUND_FLOOR)
        if projection.unknown or charged + projection.reserved > available:
            raise MissionError("The profile can no longer cover this reservation.")
    else:
        agent_billing.require_call_capacity(conn, now, cap, plan.max_tokens)


def _resolve(
    conn: sqlite3.Connection, plan: Plan, routes: tuple[RecordingRoute, ...], current: sqlite3.Row | None = None,
) -> dict:
    """Derive the grant, routes and ceilings under the same lock used for reservation or dispatch."""
    from forven.research_missions import research_policy

    planning_ledger.require_writer(conn)
    check_ledger(conn)
    with db.kv_read_scope(connection=conn):
        now = _now()
        if not policy.shadow_enabled() or _time(plan.source_at) > now:
            raise MissionError("Planning requires an active rehearsal and a current event.")
        access = research_policy.require(conn, plan.version, mode=plan.mode, scope=plan.scope, source_at=plan.source_at)
        grant = access["grant"]
        if (access["active_experiments"] >= grant["concurrency"]
                or access["used_experiments"] >= grant["max_experiments"]):
            raise MissionError("No granted research slot remains for this planning request.")
        pairs, revision, identity, worker_version = _configured(conn, "brain")
        effect = repo.digest([plan.scope, _time(plan.source_at).isoformat(), sorted(plan.options)])
        request = repo.digest(plan.model_dump(exclude={"decision_id"}))
        prior = conn.execute("""
            SELECT * FROM research_planning_calls
            WHERE decision_id=? OR evidence_digest=? ORDER BY attempt DESC LIMIT 1
        """, (plan.decision_id, effect)).fetchone()
        start = 0
        if prior:
            if (prior["decision_id"] != plan.decision_id or prior["request_digest"] != request
                    or prior["policy_digest"] != access["digest"] or prior["grant_id"] != access["grant_id"]
                    or prior["route_revision"] != revision or prior["worker_identity"] != identity
                    or prior["worker_revision"] != worker_version):
                raise MissionError("The prior request, grant or configured routes changed.")
            if current is not None:
                if prior["id"] != current["id"] or _time(prior["requested_at"]).date() != now.date():
                    raise MissionError("The planning reservation is stale. Release the unsent request.")
                start = prior["attempt"]
            elif prior["state"] == "released" and prior["reason"] == "rejected":
                start = prior["attempt"] + 1
            else:
                raise MissionError("The planning decision already has an attempt. Inspect its receipt.")
        evidence = {route.pair: route for route in routes}
        if len(evidence) != len(routes) or len(routes) > 9:
            raise MissionError("The recording contains conflicting or excessive route evidence.")
        if not plan.allow_fallback or plan.pinned:
            pairs = pairs[:1]
        reason = "No permitted alternative remains."
        for index in range(start, len(pairs)):
            pair = pairs[index]
            proof = evidence.get(pair)
            try:
                _check_candidate(plan, grant, pair, proof, now)
            except MissionError as err:
                if current is not None:
                    raise
                reason = str(err)
                continue
            if proof is None:
                raise MissionError("Missing route evidence.")
            if current is not None and (current["route_id"] != repo.digest(pair)
                                        or current["destination"] != proof.destination
                                        or current["max_tokens"] != plan.max_tokens):
                raise MissionError("The reserved route or ceiling changed.")
            _capacity(conn, now, plan, grant, current["id"] if current else None)
            return {
                "request_digest": request, "policy_digest": access["digest"], "grant_id": access["grant_id"],
                "worker_identity": identity, "worker_revision": worker_version, "evidence_digest": effect,
                "requested_at": now.isoformat(timespec="microseconds"), "attempt": index,
                "route_id": repo.digest(pair), "route_revision": revision, "destination": proof.destination,
            }
        raise MissionError(reason)


def _verified(
    conn: sqlite3.Connection, plan: Plan, routes: tuple[RecordingRoute, ...], current: sqlite3.Row | None = None,
) -> dict:
    try:
        return _resolve(conn, plan, routes, current)
    except (BillingHold, sqlite3.Error, ValueError, KeyError, TypeError, IndexError, AttributeError, OverflowError) as exc:
        raise MissionError("The recording, grant or spending ledger could not be verified.") from exc


def explain_recording(conn: sqlite3.Connection, plan: Plan, routes: tuple[RecordingRoute, ...]) -> dict:
    """Evaluate a supplied recording inside a read snapshot without reserving or claiming permission."""
    try:
        selection = _verified(conn, plan, routes)
    except MissionError as exc:
        return {"status": "hold", "reason": str(exc)}
    return {"status": "eligible", "reason": "Eligible for this recording only.", "access": "recording",
            "destination": selection["destination"], "route_id": selection["route_id"],
            "fallback_count": selection["attempt"], "price_version": _PRICE, "max_microusd": plan.max_tokens}


def reserve(conn: sqlite3.Connection, plan: Plan, routes: tuple[RecordingRoute, ...]) -> str:
    """Reserve a single recording. Commit before dispatch. No queue or agent task is started."""
    selection = _verified(conn, plan, routes)
    call_id = repo.new_id()
    # Task ID 0 is the profile's non-worker journal slot. The dedicated planning
    # task identity is decision_id. Never invent an agent or Brain queue ID.
    conn.execute("""
        INSERT INTO agent_call_reservations(id,task_id,agent_id,provider,model_id,requested_at,max_cost_microusd,
                                            capped,state,updated_at)
        VALUES(?,0,'research-planner',?,?,?,?,1,'pending',?)
    """, (call_id, _PROVIDER, selection["route_id"], selection["requested_at"], plan.max_tokens, selection["requested_at"]))
    conn.execute("""
        INSERT INTO research_planning_calls(
            id,decision_id,request_digest,policy_digest,policy_version,grant_id,requested_at,
            worker_identity,worker_revision,evidence_digest,attempt,route_id,route_revision,destination,price_version,
            max_tokens,max_microusd,state)
        VALUES(:id,:decision_id,:request_digest,:policy_digest,:version,:grant_id,:requested_at,
               :worker_identity,:worker_revision,:evidence_digest,:attempt,:route_id,:route_revision,:destination,
               :price,:maximum,:maximum,'reserved')
    """, {**selection, "id": call_id, "decision_id": plan.decision_id, "version": plan.version,
          "price": _PRICE, "maximum": plan.max_tokens})
    return call_id


def dispatch(conn: sqlite3.Connection, call_id: str, plan: Plan, routes: tuple[RecordingRoute, ...]) -> None:
    """Commit this send marker before consulting the fake. A restart must never resend."""
    row = planning_ledger.record(conn, call_id)
    if row["state"] != "reserved" or row["decision_id"] != plan.decision_id:
        raise MissionError("The planning attempt is no longer reserved.")
    _verified(conn, plan, routes, row)
    conn.execute("UPDATE research_planning_calls SET state='dispatched' WHERE id=?", (call_id,))


def release(conn: sqlite3.Connection, call_id: str) -> None:
    planning_ledger.release(conn, call_id, policy.now())


def reject(conn: sqlite3.Connection, call_id: str) -> str:
    return planning_ledger.reject(conn, call_id, policy.now())


def settle(conn: sqlite3.Connection, call_id: str, receipt: dict | None) -> str:
    def record_charge(incoming: int, outgoing: int, cost: float) -> None:
        call, _ = agent_billing._journal_call(conn, call_id)
        agent_billing.write_call_receipt(conn, call, incoming, outgoing, cost, cost)

    return planning_ledger.settle(conn, call_id, receipt, policy.now(), record_charge)
