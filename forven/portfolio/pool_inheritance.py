"""Read-only fit census and explicitly reviewed continuity of a simulated flat book.

Keep old positions with the incumbent exit owner. No broker call, raw legacy
status or label can supply an authority or fabricate an historical fill.
"""

from __future__ import annotations

import sqlite3
from decimal import Decimal
from typing import Literal

from pydantic import StrictBool

from forven.live_pool import plan_order
from forven.portfolio import pool_commands as commands
from forven.portfolio import pool_lifecycle as life
from forven.portfolio import pool_rollout as roll
from forven.portfolio.ledger import Conflict, event
from forven.portfolio.models import (
    Batch,
    Fraction,
    Frozen,
    Key,
    Millis,
    Positive,
    encode,
    identity,
)
from forven.portfolio.ownership import Writer, atomic, authorize, pending
from forven.portfolio.pool_ledger import legs
from forven.portfolio.pool_models import Settings, Terms
from forven.portfolio.pool_paper import Prerequisites, review, tracking


class History(Frozen):
    """Exact approved prior tier and the whole strategy loss path at the prior cutoff."""

    scope: Key
    binding: Key
    legacy_mandate: Key
    first_enrollment_ms: Millis
    reviewed_ms: Millis
    review_expires_ms: Millis
    reviewer: Key
    tier: Fraction
    drawdown_usd: Positive
    ceiling_usd: Positive
    stage_attestation: Key
    ledger_source: Key
    through_ms: Millis
    matched: StrictBool
    complete: StrictBool
    settled: tuple[life.Cycle, ...]
    holds: tuple[Key, ...] = ()

    @property
    def key(self) -> str:
        return identity(self)


class Capacity(Frozen):
    """Per version and balance. Missing signals and unknown inputs never imply zero."""

    scope: Key
    strategy: Key
    result: Key | None
    equity: Positive
    status: Literal["trial", "normal_only", "neither", "unknown"]
    normal: bool | None
    smaller: bool | None
    pinned: Fraction | None
    selected: Fraction | None
    reasons: tuple[Key, ...]
    snapshot: Key
    as_of_ms: Millis


def census(
    conn: sqlite3.Connection,
    scope: str,
    batch: Batch,
    settings: Settings,
    balances: tuple[Decimal, ...],
) -> tuple[Capacity, ...]:
    """Counterfactual free-account orders at one common market cut. Never edit the book."""
    from forven.portfolio.ownership import Account

    if (
        batch.snapshot.scope.network != "simulation"
        or batch.snapshot.scope.book != "main"
        or Account(network="simulation", owner=batch.snapshot.scope.wallet).key != scope
        or not balances
        or any(not x.is_finite() or x <= 0 for x in balances)
    ):
        raise Conflict("census_scope")
    routes = {x.asset: x for x in settings.routes}
    roster = set(batch.expected) | {
        r[0]
        for r in conn.execute(
            "SELECT binding FROM pool_lifecycle WHERE scope=?", (scope,)
        )
    }
    out = []
    for strategy in sorted(roster):
        state = life.get(conn, scope, strategy)
        signals = [i for i in batch.intents if i.strategy_id == strategy]
        for amount in balances:
            s = batch.snapshot.model_copy(
                update={
                    "equity_usd": amount,
                    "exposures": (),
                    "positions": (),
                    "high_water_usd": amount,
                    "start_usd": amount,
                    "daily_floor_usd": amount * (1 - settings.limits.day_loss),
                    "drawdown_floor_usd": amount * (1 - settings.limits.drawdown),
                }
            )
            pin = state.pinned if state and state.stage == "trial" else None
            for i in signals or [None]:
                t = settings.requests.get(i.intent_id) if i else None
                route = routes.get(i.asset) if i else None
                fit = None
                reason = "no_current_signal" if not i else "order_context_unknown"
                if (
                    i
                    and t
                    and route
                    and (
                        not state
                        or (
                            i.result_revision == state.result
                            and state.asset == i.asset
                            and identity(t.contract) == state.contract
                        )
                    )
                ):
                    stage = (
                        "trial"
                        if pin
                        else "normal"
                        if state and state.stage == "normal"
                        else "select"
                    )
                    if not pin or pin in t.tiers:
                        try:
                            closes = (
                                life.gross_history(conn, scope, state, i.cutoff_ms)
                                if state and t.contract.mode == "kelly"
                                else None
                            )
                            t = Terms.model_validate(
                                {
                                    **t.model_dump(),
                                    "stage": stage,
                                    "pinned": pin,
                                    "consent_id": None,
                                    "closes": closes,
                                }
                            )
                            fit = plan_order(
                                i, t, s, batch.policy, settings.limits, route
                            )
                        except Conflict as exc:
                            reason = str(exc)
                    else:
                        reason = "pinned_tier_unavailable"
                known = bool(fit and fit.normal and fit.status != "unknown")
                out.append(
                    Capacity(
                        scope=scope,
                        strategy=strategy,
                        result=i.result_revision
                        if i
                        else state.result
                        if state
                        else None,
                        equity=amount,
                        status=fit.status if fit else "unknown",
                        normal=not fit.normal.blockers if known else None,
                        smaller=any(
                            not x.blockers and x.units < fit.normal.units
                            for x in fit.trials
                        )
                        if known
                        else None,
                        pinned=pin,
                        selected=fit.selected.tier if fit and fit.selected else None,
                        reasons=fit.reasons if fit else (reason,),
                        snapshot=batch.snapshot.snapshot_id,
                        as_of_ms=s.as_of_ms,
                    )
                )
    return tuple(out)


@atomic
def inherit(
    conn: sqlite3.Connection,
    w: Writer,
    cmd: commands.Command,
    actor: str,
    access: life.Access,
    prior: History,
    gate: Prerequisites,
    now: int,
) -> commands.Receipt:
    """One version at a time, before the first mandate. Preserve a trial pin or a proven normal tier."""
    if receipt := commands.duplicate(conn, w, cmd, actor):
        return receipt
    owner = authorize(conn, w, now)
    life._gate(conn, w, access, now)
    spec = tracking(conn, w.account, access.binding)
    if (
        prior.scope != w.account
        or prior.binding != access.binding
        or prior.reviewer == actor
        or owner["state"] != "paused"
        or owner["incident"]
        or pending(conn, w.account)
        or roll.active(conn, w.account)
        or legs(conn, w.account)
        or conn.execute(
            "SELECT 1 FROM pool_mandates WHERE account=?", (w.account,)
        ).fetchone()
        or conn.execute(
            "SELECT 1 FROM pool_exits WHERE account=?", (w.account,)
        ).fetchone()
        or not prior.complete
        or not prior.matched
        or not prior.legacy_mandate
        or not spec.bound_ms
        <= prior.first_enrollment_ms
        <= prior.through_ms
        <= prior.reviewed_ms
        <= now
        < prior.review_expires_ms
        or life.get(conn, w.account, spec.strategy)
        or prior.tier not in (Decimal(".25"), Decimal(".5"), Decimal(".75"), 1)
        or (prior.tier == 1) != access.migrated_normal
        or (prior.tier == 1 and (not access.normal_allowed or not prior.settled))
        or (prior.tier < 1 and prior.tier not in access.authorized_tiers)
        or not review(conn, w.account, spec.key, now, gate).qualified
    ):
        raise Conflict("inheritance_unproven")
    last = None
    seen = set()
    for item in prior.settled:
        if (
            item.cycle_id in seen
            or item.binding != spec.key
            or not item.units
            or item.forced
            or not prior.first_enrollment_ms <= item.closed_ms <= prior.through_ms
            or last is not None
            and item.closed_ms <= last
            or not item.adverse_usd
            or item.net_usd is None
            or item.cost_usd is None
            or item.budget_usd is None
            or not all(
                (
                    item.arrival_known,
                    item.bounded,
                    item.protected,
                    item.intended_exit,
                    item.reconciled,
                    item.telemetry,
                )
            )
        ):
            raise Conflict("inheritance_cycle_missing")
        last = item.closed_ms
        seen.add(item.cycle_id)
    receipt = commands.commit(
        conn, w, cmd, actor, "inherit", access.binding, (prior, access, gate), now
    )
    for item in prior.settled:
        conn.execute(
            "INSERT INTO pool_cycles VALUES(?,?,?,?,?)",
            (w.account, spec.strategy, item.cycle_id, item.closed_ms, encode(item)),
        )
    state = life.Progress(
        binding=spec.key,
        strategy=spec.strategy,
        result=spec.result,
        asset=spec.asset,
        contract=spec.contract,
        policy=access.policy,
        mandate=access.mandate,
        enrolled_ms=prior.first_enrollment_ms,
        approved_drawdown_usd=prior.drawdown_usd,
        required=spec.policy.required_cycles,
        stage="normal" if prior.tier == 1 else "trial",
        pinned=prior.tier if prior.tier < 1 else None,
        last_close_ms=last,
        inherited_from=prior.key,
        inherited_ceiling_usd=prior.ceiling_usd,
        holds=prior.holds,
    )
    state = state.model_copy(update=life._totals(conn, w.account, state))
    life._save(conn, w.account, state, now, "inherited_strategy")
    event(
        conn,
        w.account,
        identity("inherit", prior.key),
        "inherited_proof",
        prior.binding,
        prior.through_ms,
        now,
        {"proof": prior, "actor": actor, "receipt": receipt},
    )
    return receipt
