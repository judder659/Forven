"""Synthetic approvals only. Deliberately absent from the application package."""

import sqlite3
from decimal import Decimal as D
from typing import Any

from forven.portfolio import pool_commands as cmd
from forven.portfolio import pool_protection as stops
from forven.portfolio import pool_rollout as roll
from forven.portfolio.examples import T
from forven.portfolio.models import Batch, identity
from forven.portfolio.ownership import Writer
from forven.portfolio.pool_health import Checkpoint, Mark, mark
from forven.portfolio.pool_ledger import legs, signed
from forven.portfolio.pool_lifecycle import Access
from forven.portfolio.pool_models import Settings
from forven.portfolio.pool_paper import DAY

ACTOR = "mock-operator"


def observation(c: sqlite3.Connection, w: Writer, b: Batch, at: int) -> roll.Check:
    active = legs(c, w.account)
    assets = {m.asset: m for m in b.snapshot.markets}
    protection = {}
    for asset in assets:
        state = stops.current(c, w.account, asset)
        if state and state.stop:
            protection[asset] = identity(state.stop)
    return roll.Check(
        account=w.account,
        epoch=w.epoch,
        at_ms=at,
        through_ms=at,
        positions={a: signed(active, a) for a in assets},
        marks={a: m.mark for a, m in assets.items()},
        equity=b.snapshot.equity_usd,
        orders=(),
        protection=protection,
        book=stops.identity_of(active),
        cursor=identity(active),
        source="independent_recorder",
        complete=True,
        fenced=True,
        history_verified=True,
    )


def handoff(
    c: sqlite3.Connection, w: Writer, b: Batch, at: int = T - 100
) -> roll.Handoff:
    return roll.Handoff(
        first=observation(c, w, b, at - 60_000),
        last=observation(c, w, b, at),
        prior_stopped=True,
        changing_owner=False,
    )


def proposal(
    w: Writer, b: Batch, s: Settings, access: dict[str, Access], **changes: Any
) -> roll.Proposal:
    return roll.Proposal(
        **{
            "network": "simulation",
            "venue": "recording_cross",
            "account": w.account,
            "epoch": w.epoch,
            "build": "r8-fake",
            "policy": identity(b.policy, s.limits),
            "mandate": "permit",
            "operator": ACTOR,
            "incident_contact": "on-call-test",
            "response_plan": "drill",
            "change": "pilot",
            "start_ms": T - 101,
            "expires_ms": T + DAY,
            "min_equity": "20",
            "max_equity": "10000",
            "protection": identity(s.limits, b.policy.gap_fraction),
            "stress_fraction": s.limits.total,
            "max_loss_usd": b.snapshot.equity_usd * s.limits.total,
            "max_cost_bps": "30",
            "contracts": {
                i.strategy_id: roll.contract_key(i, s.requests[i.intent_id])
                for i in b.intents
            },
            "bindings": {k: v.binding for k, v in access.items()},
            "routes": {r.asset: identity(r) for r in s.routes},
            "leverage": {m.asset: m.coin_leverage for m in b.snapshot.markets},
            "automatic_entry": True,
            "automatic_graduation": False,
            "automatic_demotion": False,
            "allow_reopen": True,
            "paused_exits": True,
            **changes,
        }
    )


def evidence(p: roll.Proposal, at: int = T - 100) -> roll.Evidence:
    return roll.Evidence(
        proposal=p.key,
        reviewed_by="test-reviewer",
        reviewed_ms=at - 1,
        expires_ms=at + DAY,
        inventory="fake-inventory",
        backup="fake-backup",
        restored="fake-backup",
        trace="fake-trace",
        study="synthetic",
        window_start=at - 7 * DAY - 2,
        window_end=at - 2,
        monitored_ms=7 * DAY,
        eligible_signals=tuple(str(x) for x in range(25)),
        unexplained=0,
        unauthorized=0,
        duplicates=0,
        missed_stops=0,
        mismatches=0,
        prospective=True,
        preregistered=True,
        complete=True,
        engineering=True,
        economic=True,
        coverage=True,
        recovery=True,
        operator_ui=True,
        isolated_restore=True,
        rollback_compatible=True,
        audit=p.bindings,
        fit=p.bindings,
        controls=p.routes,
    )


def approved(
    c: sqlite3.Connection,
    w: Writer,
    action: cmd.Action,
    subject: str,
    facts: Any,
    at: int,
    actor: str = ACTOR,
) -> cmd.Command:
    preview = cmd.preview(c, w.account, actor, action, subject, facts, at, at + 1000)
    return cmd.Command(
        request_id=identity(action, preview),
        preview=preview,
        confirmation=preview.digest,
    )


def switch(
    c: sqlite3.Connection,
    w: Writer,
    b: Batch,
    p: roll.Proposal,
    at: int = T - 100,
    proof: roll.Evidence | None = None,
    h: roll.Handoff | None = None,
) -> cmd.Receipt:
    proof = proof or evidence(p, at)
    checks = h or handoff(c, w, b, at)
    action = (
        "arm"
        if p.change == "pilot"
        else "rollback"
        if p.change == "rollback"
        else "expand"
    )
    command = approved(c, w, action, p.key, (p, proof, checks), at)
    return roll.arm(c, w, command, p, proof, checks, ACTOR, at)


def control(
    c: sqlite3.Connection, w: Writer, b: Batch, action: roll.Control, at: int
) -> cmd.Receipt:
    p = roll.active(c, w.account)
    op = roll.Operation(
        action=action,
        release=p.key if p else None,
        reason="test",
        resolution="reviewed",
        check=observation(c, w, b, at) if action in ("resume", "recover") else None,
    )
    command = approved(c, w, action, w.account, op, at)
    return roll.control(c, w, command, op, ACTOR, at)


def runtime(c: sqlite3.Connection, w: Writer, b: Batch) -> roll.Runtime | None:
    p = roll.active(c, w.account)
    if not p:
        return None
    item = c.execute(
        "SELECT detail FROM pool_marks WHERE account=?", (w.account,)
    ).fetchone()
    return roll.Runtime(
        release=p.key,
        build=p.build,
        snapshot=b.snapshot.snapshot_id,
        checkpoint=identity(Checkpoint.model_validate_json(item[0]))
        if item
        else "absent",
        cost_bps="1.5",
        routes_certified=True,
        authority_current=True,
        recovery_available=True,
    )


def activate(
    c: sqlite3.Connection, w: Writer, b: Batch, s: Settings, access: dict[str, Access]
) -> int:
    switch(c, w, b, proposal(w, b, s, access))
    item = Mark(
        identifier="first",
        at_ms=T - 3,
        previous=None,
        sequence=1,
        equity=b.snapshot.equity_usd,
        flow=0,
        prices={m.asset: m.mark for m in b.snapshot.markets},
        history_complete=True,
        account=w.account,
        cause="baseline",
        precision=".01",
    )
    assert mark(c, w, item, T - 3, journal_net=D(0), positions_match=True)
    return control(c, w, b, "resume", T - 1).generation
