"""Append-only decision and observation evidence. No venue or network access.

Writers take a caller-owned transaction. Natural identity collisions are compared
against the entire normalized payload, never silently replaced.
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any

from forven.portfolio.allocation import allocate
from forven.portfolio.models import Batch, PolicySnapshot, encode, identity
from forven.portfolio.snapshot import issues


class Conflict(ValueError):
    """An immutable key was reused with different evidence or authority."""


def _transaction(conn: sqlite3.Connection) -> None:
    if not conn.in_transaction:
        raise RuntimeError("portfolio writer requires a transaction")


def policy(
    conn: sqlite3.Connection,
    scope: str,
    revision: PolicySnapshot,
    *,
    action: str = "evaluation",
    parent: str | None = None,
) -> None:
    _transaction(conn)
    data = encode(revision)
    conn.execute(
        """INSERT INTO portfolio_policies(scope,revision,parent_revision,effective_ms,action,payload)
           VALUES (?,?,?,?,?,?) ON CONFLICT(scope,revision) DO NOTHING""",
        (scope, revision.revision, parent, revision.effective_ms, action, data),
    )
    saved = conn.execute(
        "SELECT payload,parent_revision,action FROM portfolio_policies WHERE scope=? AND revision=?",
        (scope, revision.revision),
    ).fetchone()
    if tuple(saved) != (data, parent, action):
        raise Conflict("policy_revision_conflict")


def event(
    conn: sqlite3.Connection,
    scope: str,
    event_id: str,
    kind: str,
    subject: str,
    occurred_ms: int,
    received_ms: int,
    data: dict[str, Any],
) -> bool:
    _transaction(conn)
    if (
        not scope
        or not event_id
        or not kind
        or not subject
        or min(occurred_ms, received_ms) < 0
    ):
        raise ValueError("invalid_event")
    payload = encode(data)
    cursor = conn.execute(
        """INSERT INTO portfolio_events(scope,event_id,kind,subject,occurred_ms,received_ms,payload)
           VALUES (?,?,?,?,?,?,?) ON CONFLICT(scope,event_id) DO NOTHING""",
        (scope, event_id, kind, subject, occurred_ms, received_ms, payload),
    )
    if cursor.rowcount:
        return True
    saved = conn.execute(
        "SELECT kind,subject,occurred_ms,payload FROM portfolio_events WHERE scope=? AND event_id=?",
        (scope, event_id),
    ).fetchone()
    # Receiving an identical exchange event later is a no-op. Preserve first receipt time.
    if tuple(saved) != (kind, subject, occurred_ms, payload):
        raise Conflict("event_identity_conflict")
    return False


@dataclass(frozen=True, slots=True)
class PreparedBatch:
    """Only immutable SQLite values cross the transaction boundary."""

    batch_id: str
    meta: tuple[str | int | None, ...]
    payload: str
    digest: str
    rows: tuple[tuple[str | int | None, ...], ...]


def prepare_batch(
    *,
    batch_id: str,
    snapshot_id: str,
    scope: str,
    mode: str,
    run_id: str,
    revision: str | None,
    as_of_ms: int,
    complete: bool,
    expected: int,
    received: int,
    inputs: dict,
    summary: dict,
    decisions: Iterable[dict],
) -> PreparedBatch:
    """Serialize and digest once before taking SQLite's writer lock."""
    decisions = list(decisions)
    summary = {**summary, "decision_digest": identity(decisions)}
    if mode == "observe":
        # One small histogram per scan, prepared before taking the writer.
        # Page totals should never need to decode every full quote receipt.
        groups = Counter(
            (
                d["outcome"],
                next(iter(d.get("reasons") or ()), None),
                d.get("lot_check") or "unchecked",
            )
            for d in decisions
        )
        summary["observation_groups"] = [
            [*group, count] for group, count in groups.items()
        ]
    encoded = encode(inputs)
    digest = identity(encoded)
    meta = (
        snapshot_id,
        scope,
        mode,
        run_id,
        revision,
        as_of_ms,
        int(complete),
        expected,
        received,
        encode(summary),
    )
    rows = tuple(
        (
            d["decision_id"],
            batch_id,
            d["intent_id"],
            d["strategy_id"],
            d["asset"],
            d["side"],
            d["stage"],
            d["family"],
            d["outcome"],
            next(iter(d.get("reasons") or ()), None),
            as_of_ms,
            encode(d),
        )
        for d in decisions
    )
    return PreparedBatch(batch_id, meta, encoded, digest, rows)


def write_batch(conn: sqlite3.Connection, prepared: PreparedBatch) -> None:
    _transaction(conn)
    batch_id, meta, digest = prepared.batch_id, prepared.meta, prepared.digest
    inserted = conn.execute(
        """INSERT INTO portfolio_batches
           (batch_id,snapshot_id,scope,mode,run_id,policy_revision,as_of_ms,complete,expected,received,summary)
           VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(batch_id) DO NOTHING""",
        (batch_id, *meta),
    ).rowcount
    if not inserted:
        prior = conn.execute(
            """SELECT snapshot_id,scope,mode,run_id,policy_revision,as_of_ms,complete,expected,received,summary,digest
               FROM portfolio_batches JOIN portfolio_inputs USING(batch_id) WHERE batch_id=?""",
            (batch_id,),
        ).fetchone()
        if prior is None or tuple(prior) != (*meta, digest):
            raise Conflict("batch_identity_conflict")
        return
    conn.execute(
        "INSERT INTO portfolio_inputs(batch_id,payload,digest) VALUES (?,?,?)",
        (batch_id, prepared.payload, digest),
    )
    conn.executemany(
        """INSERT INTO portfolio_decisions
           (decision_id,batch_id,intent_id,strategy_id,asset,side,stage,family,outcome,reason,as_of_ms,payload)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        prepared.rows,
    )


def evaluations(batch: Batch) -> dict:
    """Do the expensive calculation before entering the short write transaction."""
    rows = [
        {**d.model_dump(mode="json"), "decision_id": d.decision_id}
        for d in allocate(batch)
    ]
    problems = issues(batch)
    return {
        "batch_id": batch.batch_id,
        "snapshot_id": batch.snapshot.snapshot_id,
        "scope": batch.snapshot.scope.key,
        "mode": batch.mode,
        "run_id": batch.run_id,
        "revision": batch.policy.revision,
        "as_of_ms": batch.snapshot.as_of_ms,
        "complete": not problems,
        "expected": len(batch.expected),
        "received": len(batch.members),
        "inputs": batch.model_dump(mode="json"),
        "summary": {
            "reasons": problems,
            "counts": dict(Counter(d["outcome"] for d in rows)),
            "scope": batch.snapshot.scope.model_dump(mode="json"),
        },
        "decisions": rows,
    }


def persist(
    batch: Batch, writer: Callable[[], AbstractContextManager[sqlite3.Connection]]
) -> str:

    records = evaluations(batch)
    prepared = prepare_batch(**records)
    with writer() as conn:
        policy(conn, identity(records["scope"], batch.mode, batch.run_id), batch.policy)
        write_batch(conn, prepared)
    return records["batch_id"]


def load(conn: sqlite3.Connection, batch_id: str) -> Batch:
    row = conn.execute(
        "SELECT payload,digest FROM portfolio_inputs WHERE batch_id=?", (batch_id,)
    ).fetchone()
    if not row:
        raise LookupError("batch_unknown")
    if row[1] != identity(row[0]):
        raise Conflict("input_changed")
    parsed = Batch.model_validate_json(row[0])
    if parsed.batch_id != batch_id:
        raise Conflict("batch_changed")
    return parsed
