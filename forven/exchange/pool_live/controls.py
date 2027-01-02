"""Signed, time-bounded cutover commands. No HTTP endpoint, implicit resume, or global cancel."""

from __future__ import annotations

import sqlite3
from typing import Literal

from forven.exchange.pool_live import journal, wire, capacity
from forven.exchange.pool_live.authority import Digest, Seal
from forven.exchange.pool_live.collect import Cut
from forven.exchange.pool_live.custody import write
from forven.exchange.pool_live.session import Session
from forven.portfolio import ownership, pool_exits, pool_orders
from forven.portfolio import pool_commands as commands
from forven.portfolio import pool_ledger as ledger
from forven.portfolio import pool_lifecycle as life
from forven.portfolio import pool_maintenance as maintenance
from forven.portfolio import pool_protection as stops
from forven.portfolio import pool_rollout as roll
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import Frozen, Key, Millis, identity
from forven.portfolio.pool_models import Decision

Control = Literal[
    "arm",
    "resume",
    "pause",
    "reduce_only",
    "halt",
    "recover",
    "disarm",
    "flatten",
    "match",
    "leverage",
    "revoke",
    "exception",
]


class Instruction(Frozen):
    packet: Digest
    session: Digest
    scope: Digest
    request: Digest
    prior_revision: Millis
    epoch: Millis
    prior_state: Key
    book: Digest
    incident: Key | None
    action: Control
    subject: Key
    reason: Key
    confirmation: Literal["GO LIVE"] | None = None
    resolution: Digest | None = None
    # For a size exception the operator sees an earlier normal-only decision.
    risk: Digest | None = None
    expires_ms: Millis | None = None

    @property
    def key(self) -> str:
        return identity("hl-operator-instruction-v1", self)


class Signed(Frozen):
    instruction: Instruction
    seal: Seal


def state(c: sqlite3.Connection, scope: str) -> dict:
    row = c.execute(
        "SELECT epoch,state,incident FROM pool_owners WHERE account=?", (scope,)
    ).fetchone()
    if not row:
        raise Conflict("owner_missing")
    return {
        "scope": scope,
        "prior_revision": commands.revision(c, scope),
        "epoch": row[0],
        "prior_state": row[1],
        "incident": row[2],
        "book": stops.identity_of(ledger.legs(c, scope)),
    }


def observe(s: Session, cut: Cut) -> roll.Check:
    v = cut.view
    clean = ledger.legs(s.c, s.p.account)
    if (
        v.account != s.p.account
        or v.working
        or ownership.pending(s.c, s.p.account)
        or s.c.execute("SELECT through_ms FROM hl_identity").fetchone()[0]
        != cut.through_ms
        or not ledger.inspect(s.c, s.p.account, v.marks)["matched"]
    ):
        raise Conflict("switch_has_open_effects")
    known = {}
    for order in v.orders.values():
        if order.asset in known:
            raise Conflict("overlap_in_progress")
        known[order.asset] = identity(order)
    count = s.c.execute("SELECT count(*) FROM hl_facts").fetchone()[0]
    return roll.Check(
        account=s.p.account,
        epoch=s.p.epoch,
        at_ms=v.at_ms,
        through_ms=cut.through_ms,
        positions=v.positions,
        marks=v.marks,
        equity=v.collateral.equity,
        orders=(),
        protection=known,
        book=stops.identity_of(clean),
        cursor=identity(
            s.p.account, count, ledger.inspect(s.c, s.p.account, v.marks)["book"]
        ),
        source="hyperliquid_snapshot",
        complete=True,
        fenced=True,
        history_verified=True,
    )


def checkpoint(s: Session, cut: Cut) -> roll.Check:
    """First independent observation of a quiet book, pinned to this process."""
    now = s.clock()
    cut.current(now, s.m.max_mark_age_ms)
    with write(s.c):
        check = observe(s, cut)
        roll.reconcile(s.c, s.writer, check, now)
        journal.audit(s.c, now, "handoff_start", {"session": s.id, "check": check})
    return check


def _handoff(s: Session, cut: Cut) -> roll.Handoff:
    row = s.c.execute(
        """SELECT json_extract(detail,'$.check') FROM hl_audit WHERE kind='handoff_start'
        AND json_extract(detail,'$.session')=? ORDER BY id DESC LIMIT 1""",
        (s.id,),
    ).fetchone()
    if not row:
        raise Conflict("first_snapshot_required")
    return roll.Handoff(
        first=roll.Check.model_validate_json(row[0]),
        last=observe(s, cut),
        prior_stopped=True,
        changing_owner=True,
    )


def review_time(s: Session, d: Decision) -> int:
    """Only the last complete scan in this session can produce a review card."""
    row = s.c.execute(
        """SELECT issued_ms,outcome,content FROM hl_decisions ORDER BY issued_ms DESC,rowid DESC LIMIT 1"""
    ).fetchone()
    if not row:
        raise Conflict("size_review_missing")
    import json
    from forven.exchange.pool_live.signals import Source

    source = Source.model_validate_json(row[2])
    source.validate_for(s, row[0], entry=False)
    if source.scan.controls != s.controls(s.clock()).generation:
        raise Conflict("scanner_controls_changed")
    holds, decisions = json.loads(row[1])
    if holds or d not in (Decision.model_validate(i) for i in decisions):
        raise Conflict("size_review_changed")
    return row[0]


def match_review(s: Session, cut: Cut, asset: str) -> dict:
    """Bind a single exact virtual pair and its valuation. Never submits a venue order."""
    v = cut.view
    if (
        asset not in s.p.routes
        or journal.quarantined(s.c)
        or v.account != s.p.account
        or v.positions.get(asset) != 0
        or v.orders
        or v.working
        or not stops.verified(s.c, s.p.account, asset)
        or state(s.c, s.p.account)["prior_state"] not in ("reduce_only", "flatten")
        or s.c.execute("SELECT through_ms FROM hl_identity").fetchone()[0]
        != cut.through_ms
        or not ledger.inspect(s.c, s.p.account, v.marks)["matched"]
    ):
        raise Conflict("match_requires_reconciled_flat_venue")
    mark = v.marks[asset]
    quote = v.markets[asset].quote
    if not quote or not quote.actionable or not quote.bid <= mark <= quote.ask:
        raise Conflict("match_mark_unverified")
    proof = pool_exits.match_facts(s.c, s.p.account, asset, mark)
    if proof["net"] != 0:
        raise Conflict("match_net_changed")
    return proof


def execute(
    s: Session,
    signed: Signed,
    cut: Cut | None,
    *,
    decision: Decision | None = None,
    boundary: pool_orders.Boundary | None = None,
) -> commands.Receipt | maintenance.Ticket:
    """Review fixes the action and all sensitive terms. Only independent market facts may refresh."""
    c, w = s.c, s.writer
    now = s.clock()
    signed = Signed.model_validate(signed)
    i = signed.instruction
    signed.seal.check(s.trust, "command", i.key, now)
    if (
        i.session != s.id
        or i.packet != s.key
        or i.scope != w.account
        or signed.seal.expires_ms - signed.seal.issued_ms > 300_000
    ):
        raise Conflict("command_scope_changed")
    if cut is not None:
        cut.current(now, s.m.max_mark_age_ms)
    elif i.action not in ("pause", "reduce_only", "halt", "revoke"):
        raise Conflict("current_venue_read_required")
    with write(c):
        prior = c.execute(
            "SELECT digest FROM hl_receipts WHERE id=?", (i.request,)
        ).fetchone()
        if prior:
            if prior[0] != identity(signed):
                raise Conflict("idempotency_conflict")
            old = c.execute(
                "SELECT receipt FROM pool_commands WHERE request_id=? AND scope=?",
                (i.request, w.account),
            ).fetchone()
            if not old:
                raise Conflict("command_receipt_missing")
            return commands.Receipt.model_validate_json(old[0])
        if any(getattr(i, k) != v for k, v in state(c, w.account).items()):
            raise Conflict("operator_state_changed")
        if i.action == "recover" and journal.quarantined(s.c):
            raise Conflict("wallet_unverified")
        if i.action in ("resume", "arm", "exception", "leverage"):
            s.authority(now, growth=True)
        else:
            s._check(now)
        p = s.p
        actor = p.operator
        payload: object
        action = i.action
        if i.action == "arm":
            previous = roll.active(c, w.account)
            if p.change in ("renew", "market", "cohort"):
                action = "expand"
            if (
                i.subject != s.release
                or i.confirmation != "GO LIVE"
                or p.change not in ("pilot", "renew", "market", "cohort")
                or (previous.key if previous else None) != p.previous
            ):
                raise Conflict("pilot_subject_changed")
            handoff = _handoff(s, cut)
            if p.change in ("pilot", "market", "cohort"):
                # Recheck sizing on the second independent full venue read.
                # This can withhold a cutover, never enroll or promote a strategy.
                if cut.recovery:
                    raise Conflict("full_market_check_required")
                capacity.survey(s.m, cut.view).eligible()
            payload = (p, s.packet.evidence, handoff)
        elif i.action == "match":
            if (
                not boundary
                or boundary.positions != cut.view.positions
                or boundary.observed_ms != cut.view.at_ms
                or boundary.quotes.get(i.subject)
                != getattr(cut.view.markets.get(i.subject), "quote", None)
            ):
                raise Conflict("match_requires_fresh_venue_boundary")
            payload = match_review(s, cut, i.subject)
            if i.risk != identity("emergency_match", w.account, i.subject, payload):
                raise Conflict("match_review_changed")
        elif i.action == "leverage":
            inventory = wire.inventory(cut.view, s.m, i.subject)
            target = p.leverage.get(i.subject)
            if not target or "leverage" not in s.packet.certification.routes.get(
                i.subject, {}
            ):
                raise Conflict("uncertified_leverage")
            payload = (inventory, target, p.key)
        elif i.action in ("revoke", "exception"):
            candidate = next(
                (a for a in s.m.cohort if a.tracking.key == i.subject), None
            )
            progress = (
                life.get(c, w.account, candidate.tracking.strategy)
                if candidate
                else None
            )
            if not candidate or not progress:
                raise Conflict("strategy_missing")
            if i.action == "exception":
                if not decision or not i.expires_ms or not i.risk:
                    raise Conflict("explicit_size_review_required")
                recorded_ms = review_time(s, decision)
                if i.expires_ms > p.expires_ms:
                    raise Conflict("consent_exceeds_mandate")
                payload = life.exception_facts(
                    progress,
                    candidate.access,
                    decision,
                    i.expires_ms,
                    now,
                    s.m.limits.consent_ttl_ms,
                    recorded_ms=recorded_ms,
                )
                if payload["risk"] != i.risk:
                    raise Conflict("normal_risk_changed")
            else:
                payload = progress
        else:
            if (
                i.subject != w.account
                or i.action == "disarm"
                and not ownership.clean(c, w.account)
            ):
                raise Conflict("protected_owner_required")
            current = roll.active(c, w.account)
            if i.action == "recover" and not i.resolution:
                raise Conflict("verified_resolution_required")
            op = roll.Operation(
                action=i.action,
                reason=i.reason,
                release=current.key if current else None,
                check=observe(s, cut) if i.action in ("recover", "resume") else None,
                resolution=i.resolution,
            )
            payload = op
        preview = commands.preview(
            c,
            w.account,
            actor,
            action,
            i.subject,
            payload,
            now,
            signed.seal.expires_ms,
            writer=w,
        )
        cmd = commands.Command(
            request_id=i.request, preview=preview, confirmation=preview.digest
        )
        # Authenticate the directive once. The ordinary CAS preview is rebuilt from fresh venue facts.
        if s._command:
            raise Conflict("another_command_pending")
        s._command = (action, i.subject, cmd.digest, actor, signed.seal.expires_ms)
        try:
            result: commands.Receipt | maintenance.Ticket
            if i.action == "arm":
                result = roll.arm(c, w, cmd, p, s.packet.evidence, handoff, actor, now)
            elif i.action == "match":
                result = pool_exits.match(
                    c,
                    w,
                    boundary,
                    i.subject,
                    cut.view.marks[i.subject],
                    actor,
                    cmd,
                    now,
                )
            elif i.action == "leverage":
                result = maintenance.leverage(c, w, inventory, target, cmd, actor, now)
            elif i.action == "revoke":
                result = life.revoke(c, w, actor, cmd, progress.strategy, now)
            elif i.action == "exception":
                result = life.grant(
                    c,
                    w,
                    actor,
                    cmd,
                    candidate.access,
                    decision,
                    i.expires_ms,
                    now,
                    s.m.limits.consent_ttl_ms,
                    recorded_ms=recorded_ms,
                )
            else:
                result = roll.control(c, w, cmd, op, actor, now)
            if s._command:
                raise Conflict("operator_command_unused")
            c.execute(
                "INSERT INTO hl_receipts VALUES(?,?,?)",
                (i.request, now, identity(signed)),
            )
            journal.audit(
                c,
                now,
                "operator_directive",
                {"proof": identity(signed), "instruction": i},
            )
            return result
        finally:
            s._command = None
