"""Durable simulated order authority, fenced by account generation and owner epoch.

This module deliberately owns no production integration. It cannot bind a real
wallet, create a live trade, sign an order or register a production position.
All nonterminal quantities remain charged until affirmative settlement.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from decimal import Decimal
from typing import Any

from pydantic import StrictBool

from forven.portfolio import ledger
from forven.portfolio.authority import Grant, approvals
from forven.portfolio.execution import price_hold
from forven.portfolio.models import (
    Batch,
    Frozen,
    Key,
    Millis,
    PortfolioSnapshot,
    Positive,
    Quote,
    Scope,
    encode,
    identity,
)
from forven.portfolio.sizing import ZERO, decimal, fmt, positive

UNSENT = frozenset({"reserved", "bound", "preparing"})
UNCERTAIN = frozenset({"sending", "acknowledged", "partial", "unknown"})
TERMINAL = frozenset({"expired", "cancelled", "refused", "filled", "closed"})
Conflict = ledger.Conflict


class Fence(Frozen):
    scope: Scope
    process: Key
    epoch: Millis


class Proof(Frozen):
    """Fresh, independently reconstructed evidence. Never supplied by a REST caller."""

    as_of_ms: Millis
    snapshot_id: Key
    generation: Millis
    policy_revision: Key
    intent_digest: Key
    metadata_revision: Key
    asset: Key
    quote: Quote
    limit: Positive
    mark: Positive
    stop: Positive
    units: Positive
    step: Positive
    halted: StrictBool
    gates_clear: StrictBool
    reconciled: StrictBool
    protection_ready: StrictBool
    grant_digest: Key | None = None


def key(scope: Scope) -> str:
    if (
        scope.network != "simulation"
        or scope.wallet == "unknown"
        or scope.book != "main"
    ):
        raise Conflict("rehearsal_scope_required")
    return identity("rehearsal", scope)


_sandbox: ContextVar[sqlite3.Connection | None] = ContextVar(
    "portfolio_sandbox", default=None
)


@contextmanager
def isolated() -> Iterator[sqlite3.Connection]:
    """An ephemeral simulation database. Never open a configured profile."""
    from forven.portfolio.schema import install

    conn = sqlite3.connect(":memory:", isolation_level=None)
    token = _sandbox.set(conn)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        install(conn)
        yield conn
    finally:
        _sandbox.reset(token)
        conn.close()


@contextmanager
def writer() -> Iterator[sqlite3.Connection]:
    local = _sandbox.get()
    if local is not None:
        with local:
            local.execute("BEGIN IMMEDIATE")
            yield local
        return
    from forven.db import get_db_immediate

    with get_db_immediate(timeout_seconds=2) as conn:
        yield conn


@contextmanager
def _reader() -> Iterator[sqlite3.Connection]:
    local = _sandbox.get()
    if local is not None:
        with local:
            yield local
        return
    from forven.db import get_db_best_effort

    with get_db_best_effort() as conn:
        yield conn


def owner(conn: sqlite3.Connection, scope: str) -> dict:
    result = conn.execute(
        "SELECT * FROM portfolio_owners WHERE scope=?", (scope,)
    ).fetchone()
    if not result:
        raise Conflict("owner_missing")
    return dict(result)


def authorize(
    conn: sqlite3.Connection, fence: Fence, *, additions: bool = True
) -> dict:
    actual = owner(conn, key(fence.scope))
    if (actual["owner"], actual["epoch"]) != (fence.process, fence.epoch):
        raise Conflict("owner_changed")
    if additions and (actual["state"] != "rehearsal" or actual["incident"]):
        raise Conflict("additions_held")
    return actual


def bump(conn: sqlite3.Connection, scope: str, *, incident: str | None = None) -> None:
    conn.execute(
        """UPDATE portfolio_owners SET generation=generation+1,incident=COALESCE(incident,?),
           state=CASE WHEN ? IS NULL THEN state ELSE 'management_only' END WHERE scope=?""",
        (incident, incident, scope),
    )


def _claims(conn: sqlite3.Connection, scope: str) -> list[dict]:
    return [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM portfolio_reservations WHERE scope=? ORDER BY intent_id",
            (scope,),
        )
    ]


def _get(conn: sqlite3.Connection, scope: str, intent_id: str) -> dict:
    row = conn.execute(
        "SELECT * FROM portfolio_reservations WHERE scope=? AND intent_id=?",
        (scope, intent_id),
    ).fetchone()
    if not row:
        raise Conflict("reservation_missing")
    return dict(row)


def _save(conn: sqlite3.Connection, claim: dict, **changes: Any) -> None:
    # Updates are module-owned fields only. Terms, client and business keys are immutable.
    allowed = {
        "trade_id",
        "venue_id",
        "sent_ms",
        "state",
        "filled",
        "open_risk_usd",
        "reserved_risk_usd",
        "reserved_margin_usd",
        "protected",
    }
    if not changes.keys() <= allowed:
        raise ValueError("immutable_claim")
    change = ",".join(f"{name}=?" for name in changes)
    updated = conn.execute(
        f"UPDATE portfolio_reservations SET version=version+1,{change} WHERE scope=? AND intent_id=? AND version=?",
        (*changes.values(), claim["scope"], claim["intent_id"], claim["version"]),
    ).rowcount
    if updated != 1:
        raise Conflict("claim_changed")


def _log(
    conn: sqlite3.Connection, claim: dict, kind: str, now: int, **data: Any
) -> None:
    ledger.event(
        conn,
        claim["scope"],
        identity(claim["decision_id"], kind, claim["version"]),
        kind,
        claim["decision_id"],
        now,
        now,
        data,
    )


def inspect(scope: Scope) -> dict:
    with _reader() as conn:
        conn.execute("BEGIN")
        state = owner(conn, key(scope))
        rows = _claims(conn, state["scope"])
        positions = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM portfolio_rehearsal_positions WHERE scope=? ORDER BY trade_id",
                (state["scope"],),
            )
        ]
        return {
            "owner": state,
            "claims": rows,
            "positions": positions,
            "open_usd": fmt(sum((decimal(r["open_risk_usd"]) for r in rows), ZERO)),
            "reserved_usd": fmt(
                sum((decimal(r["reserved_risk_usd"]) for r in rows), ZERO)
            ),
            "reserved_margin_usd": fmt(
                sum((decimal(r["reserved_margin_usd"]) for r in rows), ZERO)
            ),
            "open_margin_usd": fmt(
                sum((decimal(p["margin_usd"]) for p in positions), ZERO)
            ),
            "uncertain": [r["intent_id"] for r in rows if r["state"] in UNCERTAIN],
        }


def compare_book(conn: sqlite3.Connection, snapshot: PortfolioSnapshot) -> None:
    """A new round is possible only with no unsettled capacity and the exact surviving legs."""
    scope = key(snapshot.scope)
    if any(c["state"] not in TERMINAL for c in _claims(conn, scope)):
        raise Conflict("pending_claims")
    legs = {leg.trade_id: leg for leg in snapshot.exposures}
    known = set()
    for row in conn.execute(
        """SELECT p.*,t.asset,t.side,t.strategy_id,t.entry_value_usd,r.open_risk_usd,r.terms,r.protected
           FROM portfolio_rehearsal_positions p JOIN portfolio_rehearsal_trades t USING(trade_id)
           JOIN portfolio_reservations r USING(trade_id) WHERE p.scope=? AND r.scope=?""",
        (scope, scope),
    ):
        leg = legs.get(row["trade_id"])
        terms = json.loads(row["terms"])
        if (
            not leg
            or not leg.protected
            or not row["protected"]
            or leg.stage != terms["stage"]
            or leg.family != terms["family"]
            or leg.cluster != terms["cluster"]
            or leg.remaining_cost_usd < decimal(terms["cost"]) * leg.units
            or not row["protection_id"]
            or leg.kind != "open"
            or leg.asset != row["asset"]
            or leg.side != row["side"]
            or leg.strategy_id != row["strategy_id"]
            or leg.units != decimal(row["units"])
            or leg.stop != decimal(row["stop"])
            or leg.margin_usd < decimal(row["margin_usd"])
            or abs(leg.entry * leg.units - decimal(row["entry_value_usd"]))
            > Decimal("1e-18")
        ):
            raise Conflict("position_mismatch")
        known.add(leg.trade_id)
    if known != {
        c["trade_id"] for c in _claims(conn, scope) if decimal(c["open_risk_usd"])
    }:
        raise Conflict("position_mismatch")
    if any(
        leg.kind == "pending"
        or (str(leg.trade_id).startswith("SIM-") and leg.trade_id not in known)
        for leg in snapshot.exposures
    ):
        raise Conflict("position_mismatch")


def _commitment(row: dict) -> str:
    return identity(
        row["scope"],
        row["intent_id"],
        row["decision_id"],
        row["epoch"],
        row["terms"],
        row["quantity"],
        row["reserved_risk_usd"],
        row["reserved_margin_usd"],
        row["expires_ms"],
        row["client_id"],
    )


def reserve(
    batch: Batch, fence: Fence, now: int, *, grants: tuple[Grant, ...] = ()
) -> tuple[str, ...]:
    """Claim one sealed cohort. All calculations precede the write transaction."""
    if batch.mode != "rehearsal" or batch.snapshot.scope != fence.scope:
        raise Conflict("rehearsal_scope_required")
    scope = key(fence.scope)
    records = ledger.evaluations(batch)
    if not records["complete"]:
        raise Conflict("batch_unavailable")
    approved = approvals(batch, records["decisions"], grants, now)
    prepared = ledger.prepare_batch(**records)
    intents = {i.intent_id: i for i in batch.intents}
    markets = {m.asset: m for m in batch.snapshot.markets}
    terms = []
    for d in records["decisions"]:
        if d["outcome"] != "proposed":
            continue
        intent = intents[d["intent_id"]]
        market = markets[intent.asset]
        grant = approved.get(intent.intent_id)
        if not batch.snapshot.as_of_ms <= now < d["expires_ms"]:
            raise Conflict("decision_expired")
        if (
            not market.quote
            or not market.quote.actionable
            or not intent.first_quote
            or not intent.first_quote.actionable
        ):
            raise Conflict("quote_unavailable")
        if (
            intent.first_quote.received_ms > intent.known_ms
            or now - intent.first_quote.at_ms > batch.policy.max_age_ms
            or now - market.quote.at_ms > batch.policy.max_age_ms
        ):
            raise Conflict("first_quote_stale")
        terms.append(
            (
                d,
                encode(
                    {
                        "batch_id": batch.batch_id,
                        "snapshot_id": batch.snapshot.snapshot_id,
                        "intent_digest": identity(intent),
                        "source": intent.source,
                        "grant_digest": grant.digest if grant else None,
                        "asset": intent.asset,
                        "strategy_id": intent.strategy_id,
                        "side": intent.side,
                        "worst": intent.worst_price,
                        "stop": d["rounded_stop"],
                        "target": intent.target,
                        "loss": d["loss_per_unit"],
                        "risk": d["risk_usd"],
                        "margin": d["margin_usd"],
                        "cost": d["cost_per_unit"],
                        "upper": market.upper_price,
                        "step": market.step,
                        "tick": market.tick,
                        "minimum": market.minimum_usd,
                        "metadata": market.revision,
                        "max_age": batch.policy.max_age_ms,
                        "revision": batch.policy.revision,
                        "leverage": max(intent.leverage, market.coin_leverage),
                        "as_of_ms": batch.snapshot.as_of_ms,
                        "fees": intent.fees_per_unit,
                        "family": intent.family,
                        "stage": intent.stage,
                        "cluster": intent.cluster,
                        "initial_mark": market.mark,
                        "age_origin": min(
                            batch.snapshot.as_of_ms, market.at_ms, market.quote.at_ms
                        ),
                    }
                ),
            )
        )
    with writer() as conn:
        state = authorize(conn, fence)
        if state["roster_digest"] != batch.roster_digest:
            raise Conflict("roster_changed")
        if (
            state["policy_digest"] != identity(batch.policy)
            or state["revision"] != batch.policy.revision
        ):
            raise Conflict("policy_changed")
        # A request ID refers to the same reviewed input for its entire lifetime,
        # including a decline. The event and claims commit or roll back together.
        for intent in batch.intents:
            if intent.source != "scanner":
                grant = approved.get(intent.intent_id)
                ledger.event(
                    conn,
                    scope,
                    identity("request", intent.intent_id),
                    "entry_request",
                    intent.intent_id,
                    intent.known_ms,
                    now,
                    {
                        "intent_digest": identity(intent),
                        "grant": grant.model_dump(mode="json") if grant else None,
                    },
                )
        if state["active_batch"] == records["batch_id"]:
            for d, frozen in terms:
                original = _get(conn, scope, d["intent_id"])
                if (
                    original["terms"] != frozen
                    or original["decision_id"] != d["decision_id"]
                ):
                    raise Conflict("reservation_changed")
            return tuple(d["intent_id"] for d, _ in terms)
        if (
            state["snapshot_id"] != batch.snapshot.snapshot_id
            or state["generation"] != batch.snapshot.generation
        ):
            raise Conflict("generation_changed")
        compare_book(conn, batch.snapshot)
        ledger.write_batch(conn, prepared)
        for d, frozen in terms:
            cid = identity("client", scope, d["intent_id"])
            grant = approved.get(d["intent_id"])
            expiry = d["expires_ms"]
            if grant:
                expiry = min(expiry, grant.expires_ms)
                if grant.mandate:
                    expiry = min(expiry, grant.mandate.expires_ms)
            inserted = conn.execute(
                """INSERT INTO portfolio_reservations(scope,intent_id,decision_id,version,epoch,state,terms,
                   quantity,filled,reserved_risk_usd,reserved_margin_usd,open_risk_usd,expires_ms,client_id)
                   VALUES(?,?,?,1,?,'reserved',?,?,'0',?,?,'0',?,?) ON CONFLICT(scope,intent_id) DO NOTHING""",
                (
                    scope,
                    d["intent_id"],
                    d["decision_id"],
                    fence.epoch,
                    frozen,
                    d["approved_units"],
                    d["risk_usd"],
                    d["margin_usd"],
                    expiry,
                    cid,
                ),
            ).rowcount
            if not inserted:
                raise Conflict("intent_already_claimed")
            row = _get(conn, scope, d["intent_id"])
            _log(
                conn,
                row,
                "reserved",
                now,
                risk_usd=d["risk_usd"],
                client_id=cid,
                commitment=_commitment(row),
            )
        conn.execute(
            "UPDATE portfolio_owners SET active_batch=?,generation=generation+1 WHERE scope=?",
            (records["batch_id"], scope),
        )
    return tuple(d["intent_id"] for d, _ in terms)


def _unsent(
    conn: sqlite3.Connection, fence: Fence, intent_id: str, now: int
) -> tuple[dict, dict, dict]:
    state = authorize(conn, fence)
    row = _get(conn, state["scope"], intent_id)
    terms = json.loads(row["terms"])
    if (
        row["state"] not in UNSENT
        or row["sent_ms"] is not None
        or row["epoch"] != fence.epoch
    ):
        raise Conflict("not_sendable")
    event = conn.execute(
        "SELECT payload FROM portfolio_events WHERE scope=? AND subject=? AND kind='reserved'",
        (row["scope"], row["decision_id"]),
    ).fetchone()
    if not event or json.loads(event[0]).get("commitment") != _commitment(row):
        raise Conflict("reservation_changed")
    if (
        state["active_batch"] != terms["batch_id"]
        or state["revision"] != terms["revision"]
    ):
        raise Conflict("policy_changed")
    if (
        state["snapshot_id"] != terms["snapshot_id"]
        or now < terms["as_of_ms"]
        or now >= row["expires_ms"]
    ):
        raise Conflict("decision_expired")
    return state, row, terms


def bind(fence: Fence, intent_id: str, now: int) -> str:
    """Atomic rehearsal trade + registration + binding. A failure rolls back all three."""
    with writer() as conn:
        _, row, terms = _unsent(conn, fence, intent_id, now)
        if row["state"] == "bound":
            return row["trade_id"]
        if row["state"] != "reserved":
            raise Conflict("not_bindable")
        tid = "SIM-" + row["decision_id"]
        conn.execute(
            """INSERT INTO portfolio_rehearsal_trades(trade_id,decision_id,scope,asset,side,strategy_id,status,
               opened_ms,open_units,entry_value_usd,fees_usd) VALUES(?,?,?,?,?,?,'provisional',?,'0','0','0')""",
            (
                tid,
                row["decision_id"],
                row["scope"],
                terms["asset"],
                terms["side"],
                terms["strategy_id"],
                now,
            ),
        )
        conn.execute(
            """INSERT INTO portfolio_rehearsal_positions(trade_id,scope,units,margin_usd,stop)
               VALUES(?,?,'0','0',?)""",
            (tid, row["scope"], terms["stop"]),
        )
        _save(conn, row, trade_id=tid, state="bound")
        _log(conn, row, "bound", now, trade_id=tid)
        bump(conn, row["scope"])
    return tid


def validate(row: dict, terms: dict, state: dict, proof: Proof, now: int) -> None:
    if (
        proof.generation != state["generation"]
        or proof.snapshot_id != state["snapshot_id"]
        or proof.policy_revision != state["revision"]
        or proof.intent_digest != terms["intent_digest"]
        or proof.metadata_revision != terms["metadata"]
        or proof.asset != terms["asset"]
        or proof.grant_digest != terms.get("grant_digest")
    ):
        raise Conflict("evidence_changed")
    if (
        not terms["as_of_ms"]
        <= proof.as_of_ms
        <= now
        <= terms["age_origin"] + terms["max_age"]
        or not terms["as_of_ms"]
        <= proof.quote.at_ms
        <= proof.quote.received_ms
        <= proof.as_of_ms
        or now - proof.quote.at_ms > terms["max_age"]
        or now - proof.as_of_ms > terms["max_age"]
        or now >= row["expires_ms"]
    ):
        raise Conflict("evidence_expired")
    if (
        proof.halted
        or not proof.gates_clear
        or not proof.reconciled
        or not proof.protection_ready
    ):
        raise Conflict("gate_changed")
    sign = 1 if terms["side"] == "long" else -1
    if (
        proof.units != positive(row["quantity"])
        or proof.step != positive(terms["step"])
        or proof.units % proof.step
        or proof.limit % positive(terms["tick"])
        or proof.stop != positive(terms["stop"])
        or proof.units * proof.limit < positive(terms["minimum"])
        or (terms.get("source") == "manual" and proof.limit != positive(terms["worst"]))
        or (proof.limit - positive(terms["worst"])) * sign > ZERO
        or (proof.mark - proof.stop) * sign <= ZERO
        or (proof.limit - proof.stop) * sign <= ZERO
        or (proof.limit - proof.mark) * sign < ZERO
        or max(proof.mark, proof.limit) > positive(terms["upper"])
    ):
        raise Conflict("payload_changed")
    if reason := price_hold(
        proof.quote,
        buy=sign > 0,
        limit=proof.limit,
        stop=proof.stop,
        upper=positive(terms["upper"]),
        target=positive(terms["target"]) if terms.get("target") else None,
    ):
        raise Conflict(reason)


def preflight(
    fence: Fence, intent_id: str, proof: Proof, now: int, *, sending: bool
) -> dict:
    """Fence leverage separately from the single durable transition to sending."""
    with writer() as conn:
        state, row, terms = _unsent(conn, fence, intent_id, now)
        if row["state"] != ("preparing" if sending else "bound"):
            raise Conflict("registration_required")
        validate(row, terms, state, proof, now)
        # A proof observed before the latest externally confirmed fill or stop
        # cannot describe the resulting book, even when its TTL has not elapsed.
        latest = conn.execute(
            """SELECT max(e.received_ms) FROM portfolio_events e JOIN portfolio_reservations r
               ON r.scope=e.scope AND r.decision_id=e.subject
               WHERE e.scope=? AND e.kind IN ('entry_fill','exit_fill','protected','terminal')""",
            (state["scope"],),
        ).fetchone()[0]
        if latest and proof.as_of_ms < latest:
            raise Conflict("evidence_expired")
        for other in _claims(conn, state["scope"]):
            if (
                other["state"] in UNCERTAIN
                or (other["state"] == "preparing" and other["intent_id"] != intent_id)
                or (decimal(other["open_risk_usd"]) and not other["protected"])
            ):
                raise Conflict("outstanding_order")
        linked = conn.execute(
            """SELECT 1 FROM portfolio_rehearsal_trades t JOIN portfolio_rehearsal_positions p USING(trade_id)
               WHERE t.trade_id=? AND t.status='provisional' AND t.decision_id=? AND p.stop=?
               AND t.scope=? AND t.scope=p.scope AND t.asset=? AND t.side=? AND t.strategy_id=?""",
            (
                row["trade_id"],
                row["decision_id"],
                terms["stop"],
                state["scope"],
                terms["asset"],
                terms["side"],
                terms["strategy_id"],
            ),
        ).fetchone()
        if not linked:
            raise Conflict("registration_missing")
        payload = {
            "client_id": row["client_id"],
            "trade_id": row["trade_id"],
            "asset": terms["asset"],
            "side": terms["side"],
            "units": fmt(proof.units),
            "limit": fmt(proof.limit),
            "stop": terms["stop"],
            "leverage": terms["leverage"],
            "expires_ms": row["expires_ms"],
        }
        if sending:
            _save(conn, row, state="sending", sent_ms=now)
            _log(
                conn,
                row,
                "sending",
                now,
                arrival_quote=proof.quote.model_dump(mode="json"),
                **payload,
            )
        else:
            _save(conn, row, state="preparing")
            _log(
                conn,
                row,
                "preparing",
                now,
                arrival_quote=proof.quote.model_dump(mode="json"),
                **payload,
            )
        bump(conn, state["scope"])
        return payload
