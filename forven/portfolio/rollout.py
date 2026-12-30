"""Local, synthetic promotion and rollback rehearsal. There is no live mode.

There is no HTTP mutation, feature flag or environment variable that turns
these synthetic owners into signers. A new owner must recover before it can
add risk. A rollback cannot revive a consumed signal or abandon an order.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Literal

from forven.portfolio import ledger
from forven.portfolio.models import Batch, Frozen, Key, Millis, identity
from forven.portfolio.reservations import (
    UNCERTAIN,
    UNSENT,
    Conflict,
    Fence,
    _claims,
    _log,
    _save,
    authorize,
    bump,
    compare_book,
    key,
    owner,
    writer,
)
from forven.portfolio.scenarios import measure
from forven.portfolio.settlement import cancel_unsent
from forven.portfolio.snapshot import issues


class Review(Frozen):
    fence: Fence
    expected_revision: Key
    generation: Millis
    action: Literal["revise", "rollback"]
    batch_id: Key
    expires_ms: Millis
    issued_ms: Millis

    @property
    def review_id(self) -> str:
        return identity("review", self)


def _fresh(batch: Batch, now: int, *, rollback: bool = False) -> int:
    key(batch.snapshot.scope)
    s, p = batch.snapshot, batch.policy
    if batch.mode != "rehearsal" or not batch.expected or s.scope != p.scope:
        raise Conflict("rehearsal_scope_required")
    if not p.approval or not p.effective_ms <= s.as_of_ms <= now < p.expires_ms:
        raise Conflict("policy_unreviewed")
    blockers = set(issues(batch))
    if rollback:
        # A downgrade holds additions even when reconciliation is still pending.
        blockers -= {
            "trading_halted",
            "reconciliation_pending",
            "submission_unknown",
            "protection_unknown",
            "position_mismatch",
            "stop_crossed",
            "slot_status_unknown",
            "correlation_unknown",
        }
    if blockers:
        raise Conflict("snapshot_unavailable")
    deadline = min(
        batch.deadline_ms,
        p.expires_ms,
        *(src.as_of_ms + p.max_age_ms for src in s.sources),
        *(market.at_ms + p.max_age_ms for market in s.markets),
        *(market.quote.at_ms + p.max_age_ms for market in s.markets if market.quote),
    )
    if now >= deadline:
        raise Conflict("snapshot_expired")
    if not rollback and measure(s, p).overages():
        raise Conflict("policy_overage")
    return deadline


def install(batch: Batch, process: str, now: int) -> Fence:
    """Install one reviewed simulation revision. A restart uses recover, never install."""
    _fresh(batch, now)
    fence = Fence(scope=batch.snapshot.scope, process=process, epoch=1)
    scope = key(fence.scope)
    with writer() as conn:
        if conn.execute(
            "SELECT 1 FROM portfolio_owners WHERE scope=?", (scope,)
        ).fetchone():
            raise Conflict("owner_exists")
        compare_book(conn, batch.snapshot)
        ledger.policy(conn, scope, batch.policy, action="install")
        conn.execute(
            """INSERT INTO portfolio_owners(scope,revision,generation,epoch,state,owner,snapshot_id,
               policy_digest,roster_digest,as_of_ms) VALUES(?,?,?,1,'rehearsal',?,?,?,?,?)""",
            (
                scope,
                batch.policy.revision,
                batch.snapshot.generation,
                process,
                batch.snapshot.snapshot_id,
                identity(batch.policy),
                batch.roster_digest,
                batch.snapshot.as_of_ms,
            ),
        )
        ledger.event(
            conn,
            scope,
            identity("installed", scope),
            "installed",
            scope,
            now,
            now,
            owner(conn, scope),
        )
    return fence


def advance(fence: Fence, batch: Batch, now: int) -> None:
    """Adopt an independently reconciled, newer snapshot between sealed cohorts."""
    _fresh(batch, now)
    with writer() as conn:
        state = authorize(conn, fence)
        s = batch.snapshot
        if (
            s.scope != fence.scope
            or state["policy_digest"] != identity(batch.policy)
            or state["roster_digest"] != batch.roster_digest
        ):
            raise Conflict("policy_changed")
        if state["generation"] + 1 != s.generation or s.as_of_ms <= state["as_of_ms"]:
            raise Conflict("generation_changed")
        compare_book(conn, s)
        conn.execute(
            """UPDATE portfolio_owners SET snapshot_id=?,generation=?,active_batch=NULL,as_of_ms=? WHERE scope=?""",
            (s.snapshot_id, s.generation, s.as_of_ms, state["scope"]),
        )
        ledger.event(
            conn,
            state["scope"],
            identity("advance", s.snapshot_id),
            "advanced",
            state["scope"],
            now,
            now,
            {"snapshot_id": s.snapshot_id, "generation": s.generation},
        )


def _hold(conn: sqlite3.Connection, state: dict, now: int, reason: str) -> None:
    """Inhibit additions first. Ambiguous or acknowledged orders retain every outstanding lot."""
    scope = state["scope"]
    conn.execute(
        "UPDATE portfolio_owners SET state='management_only',active_batch=NULL WHERE scope=?",
        (scope,),
    )
    for row in _claims(conn, scope):
        if row["state"] in UNSENT:
            cancel_unsent(conn, row, now, reason)
        elif row["state"] in UNCERTAIN and row["state"] != "unknown":
            _save(conn, row, state="unknown")
            _log(conn, row, "unknown", now, reason=reason)
    bump(conn, scope)
    ledger.event(
        conn,
        scope,
        identity("hold", state["generation"]),
        "held",
        scope,
        now,
        now,
        {"reason": reason, "epoch": state["epoch"]},
    )


def hold(fence: Fence, now: int) -> None:
    with writer() as conn:
        _hold(conn, authorize(conn, fence, additions=False), now, "operator_hold")


def recover(fence: Fence, successor: str, now: int, *, quiescent: bool) -> Fence:
    """Fence a stopped process and stay management-only. Elapsed time is never proof."""
    next_owner = Fence(scope=fence.scope, process=successor, epoch=fence.epoch + 1)
    with writer() as conn:
        state = authorize(conn, fence, additions=False)
        _hold(conn, state, now, "recovery")
        if quiescent is True:
            conn.execute(
                "UPDATE portfolio_owners SET owner=?,epoch=? WHERE scope=?",
                (successor, next_owner.epoch, state["scope"]),
            )
            ledger.event(
                conn,
                state["scope"],
                identity("takeover", next_owner.epoch),
                "recovered",
                state["scope"],
                now,
                now,
                {"old": fence.process, "new": successor, "epoch": next_owner.epoch},
            )
    if quiescent is not True:
        raise Conflict("quiescence_required")
    return next_owner


def _validate_revision(
    conn: sqlite3.Connection,
    state: dict,
    batch: Batch,
    rollback: bool,
) -> None:
    s = batch.snapshot
    if key(s.scope) != state["scope"] or batch.policy.revision == state["revision"]:
        raise Conflict("new_revision_required")
    if s.generation != state["generation"] + 1 or s.as_of_ms < state["as_of_ms"]:
        raise Conflict("generation_changed")
    if conn.execute(
        "SELECT 1 FROM portfolio_policies WHERE scope=? AND revision=?",
        (state["scope"], batch.policy.revision),
    ).fetchone():
        raise Conflict("revision_reused")
    if not rollback:
        compare_book(conn, s)


def review(fence: Fence, batch: Batch, now: int, *, rollback: bool = False) -> Review:
    """Persist a preview binding the complete policy, evidence, scope, roster and process."""
    expiry = _fresh(batch, now, rollback=rollback)
    with writer() as conn:
        state = authorize(conn, fence, additions=False)
        _validate_revision(conn, state, batch, rollback)
        proposal = Review(
            fence=fence,
            expected_revision=state["revision"],
            generation=state["generation"],
            action="rollback" if rollback else "revise",
            batch_id=batch.batch_id,
            expires_ms=expiry,
            issued_ms=now,
        )
        ledger.event(
            conn,
            state["scope"],
            proposal.review_id,
            "reviewed",
            state["scope"],
            now,
            now,
            {
                "review": proposal,
                "policy": batch.policy,
                "roster": batch.expected,
                "roster_digest": batch.roster_digest,
                "snapshot": batch.snapshot.snapshot_id,
            },
        )
        return proposal


def apply(
    proposal: Review, batch: Batch, request_id: str, confirmation: str, now: int
) -> dict:
    """Exercise an explicitly reviewed change on the simulator. No HTTP action is exposed."""
    scope = key(proposal.fence.scope)
    if (
        not request_id
        or len(request_id) > 160
        or confirmation != "CONFIRM SIMULATION " + proposal.review_id
    ):
        raise Conflict("confirmation_required")
    event_id = identity("request", request_id)
    payload = identity(proposal, batch.batch_id, confirmation)
    rollback = proposal.action == "rollback"
    with writer() as conn:
        prior = conn.execute(
            "SELECT payload FROM portfolio_events WHERE scope=? AND event_id=?",
            (scope, event_id),
        ).fetchone()
        if prior:
            saved = json.loads(prior[0])
            if saved["request_digest"] != payload:
                raise Conflict("request_changed")
            return saved["result"]
        state = authorize(conn, proposal.fence, additions=False)
        if (
            proposal.batch_id != batch.batch_id
            or proposal.generation != state["generation"]
            or proposal.expected_revision != state["revision"]
            or not proposal.issued_ms <= now < proposal.expires_ms
            or not conn.execute(
                "SELECT 1 FROM portfolio_events WHERE scope=? AND kind='reviewed' AND event_id=?",
                (scope, proposal.review_id),
            ).fetchone()
        ):
            raise Conflict("preview_stale")
        _fresh(batch, now, rollback=rollback)
        _validate_revision(conn, state, batch, rollback)
        if rollback:
            _hold(conn, state, now, "rollback")
        ledger.policy(
            conn, scope, batch.policy, action=proposal.action, parent=state["revision"]
        )
        conn.execute(
            """UPDATE portfolio_owners SET revision=?,snapshot_id=?,policy_digest=?,roster_digest=?,
               state=?,generation=generation+1,active_batch=NULL,as_of_ms=?,
               incident=CASE WHEN ? THEN incident ELSE NULL END WHERE scope=?""",
            (
                batch.policy.revision,
                batch.snapshot.snapshot_id,
                identity(batch.policy),
                batch.roster_digest,
                "management_only" if rollback else "rehearsal",
                batch.snapshot.as_of_ms,
                rollback,
                scope,
            ),
        )
        result = owner(conn, scope)
        ledger.event(
            conn,
            scope,
            event_id,
            proposal.action,
            scope,
            now,
            now,
            {
                "request_digest": payload,
                "review_id": proposal.review_id,
                "previous": state,
                "result": result,
            },
        )
        return result


def expire(fence: Fence, now: int) -> int:
    """Release only abandoned pre-send capacity. A sent order has no local TTL."""
    with writer() as conn:
        state = authorize(conn, fence, additions=False)
        stale = [
            row
            for row in _claims(conn, state["scope"])
            if row["state"] in UNSENT and row["expires_ms"] <= now
        ]
        for row in stale:
            cancel_unsent(conn, row, now, "expired")
        return len(stale)
