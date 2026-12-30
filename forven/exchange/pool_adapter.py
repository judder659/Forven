"""A fenced, network-free exchange endpoint for execution rehearsals.

This module deliberately has no access to SDK clients or credentials. Keep
the sole endpoint outside the caller's database. Every host using a given
fake wallet must use that endpoint. A production replacement would need an
independent, durable signing service with equivalent fencing.
"""

from __future__ import annotations

import secrets
import sqlite3
from dataclasses import dataclass, field
from threading import RLock
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from forven.portfolio.pool_maintenance import Action, Inventory, Ticket

from pydantic import StrictBool

from forven.portfolio import pool_lifecycle, pool_rollout
from forven.portfolio import pool_orders as orders
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import Batch, Frozen, Key, Millis, encode, identity
from forven.portfolio.ownership import Writer, authorize
from forven.portfolio.pool_models import Settings
from forven.portfolio.sizing import fmt


@dataclass(frozen=True)
class Lease:
    account: str
    epoch: int
    host: str
    writer: str = field(repr=False)
    capability: str = field(repr=False)


class Payload(Frozen):
    """Strict decimal strings preserve the power-of-ten grid and exact approved size."""

    scope: Key
    epoch: Millis
    cloid: Key
    asset: Key
    is_buy: StrictBool
    size: Key
    limit: Key
    tif: Literal["Ioc"]
    reduce_only: StrictBool
    cross: Literal[True]
    leverage: Key
    stop: Key | None
    deadline: Millis
    decision: Key
    route: Literal["recording_cross"] = "recording_cross"


def payload(wire: orders.Wire) -> Payload:
    return Payload(
        scope=wire.scope,
        epoch=wire.epoch,
        cloid=wire.client_id,
        asset=wire.asset,
        is_buy=wire.side == "buy",
        size=fmt(wire.units),
        limit=fmt(wire.limit),
        tif=wire.tif,
        reduce_only=wire.reduce_only,
        cross=True,
        leverage=fmt(wire.leverage),
        stop=fmt(wire.stop) if wire.stop is not None else None,
        deadline=wire.expires_ms,
        decision=wire.evidence,
    )


class RecordingVenue:
    """One fake endpoint across hosts and database restores. Atomically record one batch."""

    def __init__(self) -> None:
        self._lock = RLock()
        self._leases: dict[str, Lease] = {}
        self._keys: set[tuple[str, str]] = set()
        self._clock: dict[str, int] = {}
        self._posts: list[tuple[Payload, ...]] = []
        self._maintenance: list[tuple[str, str, str]] = []

    @property
    def posts(self) -> tuple[tuple[Payload, ...], ...]:
        with self._lock:
            return tuple(self._posts)

    def bind(
        self,
        conn: sqlite3.Connection,
        w: Writer,
        host: str,
        now: int,
        *,
        replace: Lease | None = None,
    ) -> Lease:
        if w.venue is not None:
            raise Conflict("recording_only")
        authorize(conn, w, now)
        with self._lock:
            prior = self._leases.get(w.account)
            if (
                not host
                or replace != prior
                or not prior
                and w.epoch != 1
                or prior
                and prior.epoch + 1 != w.epoch
            ):
                raise Conflict("signer_lease_conflict")
            new = Lease(
                w.account, w.epoch, host, identity(w.token), secrets.token_hex(32)
            )
            self._leases[w.account] = new
            return new

    def verify(self, lease: Lease, w: Writer, host: str) -> None:
        with self._lock:
            if (
                w.venue is not None
                or self._leases.get(w.account) != lease
                or lease.host != host
                or lease.epoch != w.epoch
                or lease.writer != identity(w.token)
                or lease.account != w.account
            ):
                raise Conflict("signer_fenced")

    def _use(self, w: Writer, nonce: int, keys: tuple[str, ...]) -> None:
        if (
            not keys
            or len(set(keys)) != len(keys)
            or any((w.account, k) in self._keys for k in keys)
        ):
            raise Conflict("duplicate_effect")
        if nonce <= self._clock.get(w.account, -1):
            raise Conflict("nonce_not_increasing")
        self._clock[w.account] = nonce
        self._keys.update((w.account, k) for k in keys)

    def accept(
        self,
        conn: sqlite3.Connection,
        w: Writer,
        lease: Lease,
        host: str,
        request: orders.Reservation,
        boundary: orders.Boundary,
        now: int,
        outbound: tuple[Payload, ...],
        *,
        batch: Batch | None,
        settings: Settings | None,
    ) -> None:
        """The already committed sending record precedes this final, local-only action."""
        if conn.in_transaction:
            raise Conflict("commit_attempt_first")
        with self._lock, conn:
            self.verify(lease, w, host)
            conn.execute("BEGIN IMMEDIATE")
            authorize(conn, w, now, version=request.generation + 1)
            if (
                boundary.account != w.account
                or boundary.generation != request.generation
                or not 0 <= now - boundary.nonce_ms <= 1000
                or not 0 <= now - boundary.observed_ms <= 1000
                or not boundary.feed_ok
                or not boundary.no_foreign_orders
                or not boundary.no_gaps
                or not request.wires
                or request.scope != w.account
                or encode(outbound) != encode(tuple(payload(x) for x in request.wires))
            ):
                raise Conflict("payload_changed")
            expected = {
                r[0]
                for r in conn.execute(
                    "SELECT intent FROM pool_orders WHERE account=? AND state='sending'",
                    (w.account,),
                )
            }
            if expected != {x.intent for x in request.wires}:
                raise Conflict("sending_set_changed")
            if any(x.effect == "open" for x in request.wires):
                if (
                    not batch
                    or not settings
                    or request.batch != identity(batch, settings)
                    or not boundary.reserve_for_protection
                    or not 0 <= now - boundary.heartbeat_ms < 60_000
                ):
                    raise Conflict("request_changed")
                orders.check_collateral(batch, settings, boundary)
                reviewed = orders.evaluate(conn, w.account, batch, settings)
                accepted = {d.intent: d for d in reviewed if d.status == "accepted"}
                if (
                    request.decisions != reviewed
                    or set(accepted) != expected
                    or any(wire.effect != "open" for wire in request.wires)
                ):
                    raise Conflict("decisions_changed")
                intents = {i.intent_id: i for i in batch.intents}
                pool_rollout.check_entry(
                    conn, w, boundary.runtime, batch, settings, reviewed, now
                )
            orders.check_depth(request.wires, boundary)
            for wire in request.wires:
                row = orders.order(conn, w.account, wire.intent)
                claim = orders.Claim.model_validate_json(row["claim"])
                if (
                    row["state"] != "sending"
                    or row["generation"] != request.generation
                    or not row["sent_ms"]
                    or row["sent_ms"] > now
                    or claim.batch != request.batch
                    or claim.wire != wire
                    or wire.client_id != identity(w.account, w.epoch, wire.intent)[:32]
                    or claim.start
                    and identity(boundary.decisions.get(claim.start.strategy))
                    != claim.proof
                ):
                    raise Conflict("attempt_changed")
                authorize(
                    conn,
                    w,
                    now,
                    effect=wire.effect,
                    increases_net=claim.increase,
                    continuing_exit=claim.continuing,
                )
                if wire.effect == "open":
                    decision = accepted[wire.intent]
                    if (
                        wire.evidence != decision.key
                        or not claim.start
                        or claim.start.strategy != decision.strategy
                    ):
                        raise Conflict("attempt_changed")
                    pool_lifecycle.check_entry(
                        conn,
                        w,
                        boundary.decisions[decision.strategy],
                        decision,
                        settings.requests[wire.intent],
                        intents[wire.intent],
                        claim.route,
                        now,
                    )
                if claim.increase and not claim.start:
                    orders.check_reopen(conn, w, claim, boundary, now)
                orders.check_wire(wire, claim, boundary, now)
            self._use(w, boundary.nonce_ms, tuple(x.client_id for x in request.wires))
            self._posts.append(outbound)

    @property
    def maintenance(self) -> tuple[tuple[str, str, str], ...]:
        with self._lock:
            return tuple(self._maintenance)

    def service(
        self,
        conn: sqlite3.Connection,
        w: Writer,
        lease: Lease,
        host: str,
        ticket: Ticket,
        outgoing: Action,
        now: int,
    ) -> None:
        from forven.portfolio.pool_maintenance import validate

        if conn.in_transaction:
            raise Conflict("commit_attempt_first")
        with self._lock, conn:
            self.verify(lease, w, host)
            conn.execute("BEGIN IMMEDIATE")
            validate(conn, w, ticket, now, dispatch=True)
            if encode(ticket.action) != encode(outgoing):
                raise Conflict("maintenance_payload_changed")
            self._use(w, now, (ticket.key,))
            self._maintenance.append((ticket.scope, ticket.key, encode(outgoing)))

    def confirm_absent(
        self,
        conn: sqlite3.Connection,
        w: Writer,
        lease: Lease,
        host: str,
        ticket: Ticket,
        state: Inventory,
        now: int,
    ) -> None:
        """Resolve a definitely unaccepted maintenance effect, never from a timeout alone."""
        from forven.portfolio.pool_maintenance import _absent

        if conn.in_transaction:
            raise Conflict("commit_attempt_first")
        with self._lock, conn:
            self.verify(lease, w, host)
            if (w.account, ticket.key) in self._keys or now < ticket.expires_ms:
                raise Conflict("absence_unproven")
            conn.execute("BEGIN IMMEDIATE")
            _absent(conn, w, ticket, state, now)
            # Tombstone against a stale backup and a regressed caller clock.
            self._keys.add((w.account, ticket.key))
