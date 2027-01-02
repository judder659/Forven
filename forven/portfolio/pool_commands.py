"""Optimistic, expiring operator changes in the isolated account manager.

A preview has zero effects. The caller must regenerate its facts using the
current trusted evaluator, including the actor and economic account. Only an
internal owner capability can apply it. HTTP data cannot construct a writer.
"""

from __future__ import annotations

import sqlite3
from typing import Any, Literal

from forven.portfolio.ledger import Conflict, event
from forven.portfolio.models import Frozen, Key, Millis, encode, identity
from forven.portfolio.ownership import Writer, advance, authorize

Action = Literal[
    "publish",
    "rollback",
    "exception",
    "revoke",
    "graduate",
    "pause",
    "resume",
    "arm",
    "disarm",
    "reduce_only",
    "flatten",
    "halt",
    "recover",
    "expand",
    "reserve_priority",
    "match",
    "leverage",
    "inherit",
]


class Preview(Frozen):
    scope: Key
    actor: Key
    action: Action
    current_revision: int
    expected_generation: int
    owner_epoch: int
    policy: Key
    subject: Key
    facts: Key
    issued_ms: Millis
    expires_ms: Millis

    @property
    def digest(self) -> str:
        return identity("pool-preview-v1", self)


class Command(Frozen):
    request_id: Key
    preview: Preview
    confirmation: Key

    @property
    def digest(self) -> str:
        return identity(self)


class Receipt(Frozen):
    scope: Key
    request_id: Key
    version: int
    action: Action
    actor: Key
    subject: Key
    at_ms: Millis
    command: Key
    generation: int


def revision(conn: sqlite3.Connection, scope: str) -> int:
    return conn.execute(
        "SELECT COALESCE(MAX(version),0) FROM pool_commands WHERE scope=?", (scope,)
    ).fetchone()[0]


def preview(
    conn: sqlite3.Connection,
    scope: str,
    actor: str,
    action: Action,
    subject: str,
    facts: Any,
    now: int,
    expires: int,
    *,
    writer: Writer | None = None,
) -> Preview:
    row = conn.execute(
        "SELECT generation,epoch,policy,network FROM pool_owners WHERE account=?",
        (scope,),
    ).fetchone()
    if (
        not row
        or row[3] != (writer.network if writer else "simulation")
        or writer
        and scope != writer.account
        or not 0 <= now < expires <= now + 300_000
    ):
        raise Conflict("preview_unavailable")
    return Preview(
        scope=scope,
        actor=actor,
        action=action,
        current_revision=revision(conn, scope),
        expected_generation=row[0],
        owner_epoch=row[1],
        policy=row[2],
        subject=subject,
        facts=identity(facts),
        issued_ms=now,
        expires_ms=expires,
    )


def duplicate(
    conn: sqlite3.Connection, writer: Writer, command: Command, actor: str
) -> Receipt | None:
    p = command.preview
    if (
        p.scope != writer.account
        or p.actor != actor
        or command.confirmation != p.digest
    ):
        raise Conflict("command_confirmation_required")
    prior = conn.execute(
        "SELECT digest,receipt FROM pool_commands WHERE scope=? AND request_id=?",
        (writer.account, command.request_id),
    ).fetchone()
    if prior:
        if prior[0] != command.digest:
            raise Conflict("idempotency_conflict")
        return Receipt.model_validate_json(prior[1])
    return None


def commit(
    conn: sqlite3.Connection,
    writer: Writer,
    command: Command,
    actor: str,
    action: Action,
    subject: str,
    facts: Any,
    now: int,
) -> Receipt:
    """Caller commits its action with this receipt in the SAME write transaction."""
    p = command.preview
    if duplicate(conn, writer, command, actor):
        raise Conflict("command_already_committed")
    authorize(conn, writer, now, version=p.expected_generation)
    if not p.issued_ms <= now < p.expires_ms or p != preview(
        conn,
        writer.account,
        actor,
        action,
        subject,
        facts,
        p.issued_ms,
        p.expires_ms,
        writer=writer,
    ):
        raise Conflict("stale_preview")
    if writer.venue is not None:
        writer.venue.confirm(action, subject, command.digest, actor, now)
    generation = advance(conn, writer, now)
    out = Receipt(
        scope=writer.account,
        request_id=command.request_id,
        version=p.current_revision + 1,
        action=action,
        actor=actor,
        subject=subject,
        at_ms=now,
        command=command.digest,
        generation=generation,
    )
    conn.execute(
        "INSERT INTO pool_commands VALUES(?,?,?,?,?,?,?)",
        (
            writer.account,
            out.request_id,
            out.version,
            now,
            action,
            command.digest,
            encode(out),
        ),
    )
    event(
        conn,
        writer.account,
        identity("command", out.request_id),
        "operator_command",
        subject,
        now,
        now,
        {"preview": p, "receipt": out},
    )
    return out
