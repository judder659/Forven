"""Private coordinator shared by the recorder and the independently fenced service.

Independent account observations arrive before a decision. Use one transaction
per observation and another for reservation, then a fresh boundary before the
effects boundary. This module never accepts REST commands or creates a client.
"""

from __future__ import annotations

import sqlite3
from typing import Literal

from pydantic import StrictBool

from forven.live_pool import plan_order
from forven.portfolio import pool_health as health
from forven.portfolio import pool_ledger as ledger
from forven.portfolio import pool_lifecycle as life
from forven.portfolio import pool_orders as orders
from forven.portfolio import pool_protection as stops
from forven.portfolio import pool_rollout as rollout
from forven.portfolio import pool_watch as watch
from forven.portfolio.ledger import Conflict, event
from forven.portfolio.models import (
    Amount,
    Batch,
    Frozen,
    Key,
    Millis,
    Number,
    Positive,
    VenuePosition,
    identity,
)
from forven.portfolio.ownership import (
    Writer,
    advance,
    atomic,
    authorize,
    pending,
)
from forven.portfolio.pool_models import Collateral, Decision, Risk, Settings, Terms
from forven.portfolio.pool_risk import measure
from forven.portfolio.snapshot import issues


class CloseSignal(Frozen):
    """A confirmed strategy exit independent of any simultaneous entry signal."""

    account: Key
    leg: Key
    binding: Key
    strategy: Key
    asset: Key
    bar_ms: Millis
    known_ms: Millis


class Observation(Frozen):
    """Independent facts. Journal allocations are never used to fill absent venue positions."""

    mark: health.Mark
    epoch: Millis
    positions: dict[Key, Number]
    leverage: dict[Key, Positive]
    feed_ok: StrictBool
    reserve_for_protection: StrictBool
    no_foreign_orders: StrictBool
    routes_certified: StrictBool
    authority_current: StrictBool
    recovery_available: StrictBool
    build: Key
    release: Key
    cost_bps: Amount
    grants: dict[Key, life.Access]
    collateral: Collateral | None = None
    closes: tuple[CloseSignal, ...] = ()


class Exit(Frozen):
    due: orders.Due
    asset: Key
    reason: Literal["stop", "target", "time", "signal", "residual"]


class Frame(Frozen):
    batch: Batch
    settings: Settings
    boundary: orders.Boundary
    due: tuple[Exit, ...]
    risk: Risk
    holds: tuple[Key, ...]
    decisions: tuple[Decision, ...]


def _close_requests(
    conn: sqlite3.Connection,
    w: Writer,
    book: dict[str, ledger.Leg],
    facts: Observation,
    now: int,
) -> tuple[dict[str, int], bool]:
    """Deduplicate exact callbacks even after settlement. Never release a different leg."""
    requests: dict[str, int] = {}
    invalid = False
    for action in sorted(facts.closes, key=lambda a: (a.known_ms, a.bar_ms, a.leg)):
        if action.account != w.account or not action.bar_ms <= action.known_ms <= now:
            invalid = True
            continue
        try:
            fresh = event(
                conn,
                w.account,
                identity("strategy_exit", action.leg, action.bar_ms),
                "strategy_exit",
                action.leg,
                action.bar_ms,
                now,
                {"signal": action},
            )
        except Conflict:
            invalid = True
            continue
        if not fresh:
            continue
        leg = book.get(action.leg)
        if (
            not leg
            or leg.opened_ms is None
            or action.bar_ms < leg.opened_ms
            or (action.binding, action.strategy, action.asset)
            != (leg.spec.binding, leg.spec.strategy, leg.spec.asset)
        ):
            invalid = True
            continue
        requests.setdefault(action.leg, action.known_ms)
    return requests, invalid


def obligations(
    conn: sqlite3.Connection,
    scope: str,
    batch: Batch,
    now: int,
    *,
    closes: dict[str, int] | None = None,
) -> tuple[Exit, ...]:
    """A close survives a later mark recovery or a missing scanner signal."""
    book = ledger.legs(conn, scope)
    outstanding = {
        r[0]: (r[1], r[2])
        for r in conn.execute(
            "SELECT leg_id,due_ms,units FROM pool_exits WHERE account=?", (scope,)
        )
    }
    if not outstanding.keys() <= book.keys():
        raise Conflict("unowned_exit")
    marks = {m.asset: m.mark for m in batch.snapshot.markets}
    triggered = set(stops.virtual_triggers(book, marks))
    due = []
    for key, leg in book.items():
        reason = orders.guard_exit_due(leg, batch, now)
        if closes and key in closes:
            reason = reason or "signal"
        if key in triggered:
            reason = (
                "stop"
                if leg.spec.sign * (marks[leg.spec.asset] - leg.spec.stop) <= 0
                else "target"
            )
        if key in outstanding:
            when, units = outstanding[key]
            if reason:
                # An earlier scale-out cannot mask a subsequent full stop.
                units = leg.units
            reason = reason or "residual"
        elif reason:
            when, units = (closes or {}).get(key, now), leg.units
        else:
            continue
        due.append(
            Exit(
                asset=leg.spec.asset,
                reason=reason,
                due=orders.Due(leg=key, units=units, due_ms=when),
            )
        )
    return tuple(
        sorted(due, key=lambda x: (x.reason != "stop", x.due.due_ms, x.due.leg))
    )


def prepare(
    conn: sqlite3.Connection,
    w: Writer,
    batch: Batch,
    settings: Settings,
    grants: dict[str, life.Access],
    release: rollout.Proposal,
    now: int,
) -> tuple[Batch, Settings]:
    """Build per-signal requests from the current book. One denied candidate takes no room."""
    requests = dict(settings.requests)
    routes = {r.asset: r for r in settings.routes}
    intents = []
    for i in batch.intents:
        a = grants.get(i.strategy_id)
        t = requests.get(i.intent_id)
        r = routes.get(i.asset)
        try:
            if not a or release.bindings.get(i.strategy_id) != a.binding:
                raise Conflict("missing_strategy_authority")
            if (
                not t
                or not r
                or release.contracts.get(i.strategy_id) != rollout.contract_key(i, t)
            ):
                raise Conflict("signal_outside_release")
            state = life.require(conn, w, i.strategy_id, a, now)
            if state.stage in ("verified", "paper"):
                raise Conflict(
                    "graduation_required" if state.stage == "verified" else "paper_only"
                )
            if (
                state.last_close_ms is not None
                and i.bar_ms <= state.last_close_ms
                or state.result != i.result_revision
                or state.asset != i.asset
            ):
                raise Conflict("entry_contract_changed")
            rules = t.contract.position_rules
            if not rules:
                raise Conflict("position_rules_missing")
            if reason := rules.entry_hold(now, state.last_close_ms):
                raise Conflict(reason)
            consent = None
            if (
                w.venue
                and state.grant
                and state.grant.limits
                and not state.grant.used_intent
                and state.grant.expires_ms <= now
            ):
                state = life.retire_review(conn, w, state, now)
            if state.stage == "exception":
                if (
                    not state.grant
                    or state.grant.used_intent
                    or state.grant.expires_ms <= now
                ):
                    raise Conflict("consent_changed")
                consent = state.grant.request_id
            if state.stage == "trial" and state.pinned not in t.tiers:
                raise Conflict("pinned_tier_unavailable")
            if (
                state.inherited_ceiling_usd
                and i.strategy_cap_usd > state.inherited_ceiling_usd
            ):
                raise Conflict("inherited_ceiling_exceeded")
            closes = (
                life.gross_history(conn, w.account, state, i.cutoff_ms)
                if t.contract.mode == "kelly"
                else None
            )
            t = Terms.model_validate(
                {
                    **t.model_dump(),
                    "stage": state.stage,
                    "closes": closes,
                    "pinned": state.pinned if state.stage == "trial" else None,
                    "consent_id": consent,
                }
            )
            requests[i.intent_id] = t
            i = i.model_copy(
                update={
                    "stage": "graduated" if state.stage == "normal" else "probation"
                }
            )
            fit = plan_order(i, t, batch.snapshot, batch.policy, settings.limits, r)
            if (
                w.venue
                and state.grant
                and state.grant.limits
                and not state.grant.limits.permits(a, i.side, i.bar_ms, fit)
            ):
                life.retire_review(conn, w, state, now)
                raise Conflict("consent_changed")
            size = fit.selected
            if size and (
                size.tier < 1
                and size.tier not in a.authorized_tiers
                or size.tier == 1
                and not a.normal_allowed
            ):
                raise Conflict("tier_not_authorized")
        except Conflict as exc:
            i = i.model_copy(update={"gate": i.gate or str(exc)})
        intents.append(i)
    return batch.model_copy(update={"intents": tuple(intents)}), settings.model_copy(
        update={"requests": requests}
    )


def govern(
    conn: sqlite3.Connection,
    w: Writer,
    release: rollout.Proposal,
    grants: dict[str, life.Access],
    now: int,
) -> None:
    """Apply only rights explicitly renewed for this release, separately by strategy."""
    for strategy in sorted(release.bindings):
        a = grants.get(strategy)
        state = life.get(conn, w.account, strategy)
        if not a or not state or state.stage == "paper" or a.binding != state.binding:
            continue
        try:
            if state.holds:
                if release.automatic_demotion and a.demotion_allowed:
                    life.demote(conn, w, strategy, a, now)
            elif (
                state.stage == "verified"
                and release.automatic_graduation
                and a.graduation_allowed
            ):
                life.graduate(conn, w, strategy, a, now)
        except Conflict as exc:
            if str(exc) not in {
                "entry_authority_missing",
                "graduation_not_authorized",
                "demotion_not_authorized",
            }:
                raise


def _record_exits(
    conn: sqlite3.Connection,
    w: Writer,
    book: dict[str, ledger.Leg],
    facts: Observation,
    batch: Batch,
    now: int,
    holds: list[str],
) -> tuple[Exit, ...]:
    closes, invalid_close = _close_requests(conn, w, book, facts, now)
    if invalid_close:
        holds.append("exit_binding_unknown")
        if not authorize(conn, w, now)["incident"]:
            advance(conn, w, now, incident="exit_binding_unknown")
    due = obligations(conn, w.account, batch, now, closes=closes)
    if due:
        from forven.portfolio.sizing import fmt

        changed = False
        for exit_request in due:
            action = exit_request.due
            cursor = conn.execute(
                """INSERT INTO pool_exits VALUES(?,?,?,?,?)
                   ON CONFLICT(account,leg_id) DO UPDATE SET units=excluded.units,reason=excluded.reason
                   WHERE pool_exits.units<>excluded.units""",
                (
                    w.account,
                    action.leg,
                    action.due_ms,
                    fmt(action.units),
                    exit_request.reason,
                ),
            )
            changed |= bool(cursor.rowcount)
        if changed:
            advance(conn, w, now)
        holds.append("exit_due")
    return due


def _reductions(
    conn: sqlite3.Connection,
    w: Writer,
    batch: Batch,
    settings: Settings,
    facts: Observation,
    now: int,
    book: dict[str, ledger.Leg],
    matched: bool,
) -> Frame | None:
    """Protect independently matched units while cash is under review.

    Only a fresh complete venue observation and a durable hold qualify.
    No balance reset, credit, increase, reopening or virtual match here.
    """
    row = authorize(conn, w, now)
    if (
        not w.venue
        or not matched
        or not row["incident"]
        or row["state"] not in ("reduce_only", "flatten")
        or not facts.collateral
        or not facts.no_foreign_orders
        or not rollout.active(conn, w.account)
        or not conn.execute(
            "SELECT 1 FROM pool_marks WHERE account=?", (w.account,)
        ).fetchone()
    ):
        return None
    holds = ["wallet_unverified", "entries_paused"]
    due = _record_exits(conn, w, book, facts, batch, now, holds)
    # Runtime and access proofs are deliberately absent. The only allowed
    # IOC is a checked decrease of the independently observed venue net.
    boundary = orders.Boundary(
        account=w.account,
        epoch=w.epoch,
        generation=authorize(conn, w, now)["generation"],
        observed_ms=now,
        heartbeat_ms=now,
        nonce_ms=now,
        signer=w.signer,
        feed_ok=facts.feed_ok,
        no_foreign_orders=facts.no_foreign_orders,
        no_gaps=facts.mark.history_complete,
        reserve_for_protection=False,
        cross_leverage=facts.leverage,
        collateral=facts.collateral,
        positions=facts.positions,
        quotes={m.asset: m.quote for m in batch.snapshot.markets if m.quote},
        decisions={},
    )
    return Frame(
        batch=batch,
        settings=settings,
        boundary=boundary,
        due=due,
        risk=Risk(reasons=("wallet_unverified",)),
        holds=tuple(holds),
        decisions=(),
    )


@atomic
def observe(
    conn: sqlite3.Connection,
    w: Writer,
    batch: Batch,
    settings: Settings,
    facts: Observation,
    now: int,
) -> Frame | None:
    """Rebuild after every mark or fill. An inconsistent observation commits a durable hold."""
    batch = Batch.model_validate(batch)
    settings = Settings.model_validate(settings)
    facts = Observation.model_validate(facts)
    s = batch.snapshot
    item = facts.mark
    owner = authorize(conn, w, now)
    if (
        not w.accepts(batch)
        or item.account != w.account
        or not item.at_ms == s.as_of_ms == now
        or w.epoch != facts.epoch
    ):
        raise Conflict("observation_scope_changed")
    markets = {m.asset: m for m in s.markets}
    book = ledger.legs(conn, w.account)
    if (
        not facts.feed_ok
        or not facts.no_foreign_orders
        or not item.history_complete
        or not markets
        or len(markets) != len(s.markets)
        or set(markets) != set(facts.positions)
        or set(markets) != set(facts.leverage)
        or any(leg.spec.asset not in markets for leg in book.values())
        or any(
            m.mark != item.prices.get(m.asset)
            or m.coin_leverage != facts.leverage[m.asset]
            or not 0 <= now - m.at_ms <= min(1000, batch.policy.max_age_ms)
            for m in markets.values()
        )
    ):
        advance(conn, w, now, incident="observation_incomplete")
        return None
    positions_match = all(
        ledger.signed(book, k) == n for k, n in facts.positions.items()
    )
    report = ledger.inspect(conn, w.account, item.prices)
    performance = health.mark(
        conn,
        w,
        item,
        now,
        journal_net=report["net"],
        positions_match=positions_match and report["matched"],
    )
    if not performance:
        return _reductions(
            conn,
            w,
            batch,
            settings,
            facts,
            now,
            book,
            positions_match and report["matched"],
        )
    checkpoint = health.Checkpoint.model_validate_json(
        conn.execute(
            "SELECT detail FROM pool_marks WHERE account=?", (w.account,)
        ).fetchone()[0]
    )
    # A repeated observation cannot claim to have seen a fill that arrived later.
    if checkpoint.ledger_cursor != health.cursor(conn, w.account):
        advance(conn, w, now, incident="account_mark_changed")
        return None
    watch.publish(
        conn,
        w,
        watch.Pulse(at_ms=now, as_of_ms=now, prices=item.prices, feed_ok=facts.feed_ok),
    )
    limits = settings.limits
    day, peak = performance.floors(limits.day_loss, limits.drawdown)
    covered = {a: stops.verified(conn, w.account, a, now=now) for a in markets}
    exposures = tuple(
        orders.exposure(x, markets[x.spec.asset], covered[x.spec.asset])
        for x in book.values()
    )
    snapshot = s.model_copy(
        update={
            "equity_usd": item.equity,
            "generation": authorize(conn, w, now)["generation"],
            "start_usd": performance.shares * performance.day,
            "high_water_usd": performance.shares * performance.peak,
            "daily_floor_usd": max(day, s.daily_floor_usd),
            "drawdown_floor_usd": max(peak, s.drawdown_floor_usd),
            "positions": tuple(
                VenuePosition(asset=k, signed_units=n)
                for k, n in sorted(facts.positions.items())
            ),
            "exposures": exposures,
            "exits_verified": s.exits_verified and all(covered.values()),
            "reconciled": s.reconciled and positions_match,
        }
    )
    batch = batch.model_copy(update={"snapshot": snapshot})
    active = rollout.active(conn, w.account)
    runtime = rollout.Runtime(
        release=facts.release,
        build=facts.build,
        snapshot=snapshot.snapshot_id,
        checkpoint=identity(checkpoint),
        cost_bps=facts.cost_bps,
        routes_certified=facts.routes_certified,
        authority_current=facts.authority_current,
        recovery_available=facts.recovery_available,
    )
    holds = list(issues(batch))
    if active:
        holds.extend(rollout.supervise(conn, w, now, runtime))
    else:
        holds.append("release_missing")
    if owner["state"] != "running":
        holds.append("entries_paused")
    if pending(conn, w.account):
        holds.append("pending_effect")
    if not facts.reserve_for_protection:
        holds.append("protection_capacity")
    try:
        remaining = orders.remaining_schedules(book, markets)
    except Conflict as exc:
        remaining = {}
        holds.append(str(exc))
    room = None
    try:
        if facts.collateral is None:
            raise Conflict("collateral_unverified")
        room = facts.collateral.capacity(
            w.account,
            item.at_ms,
            item.equity,
            facts.positions,
            {a: m.mark for a, m in markets.items()},
            facts.leverage,
        )
    except Conflict as exc:
        holds.append(str(exc))
    settings = settings.model_copy(
        update={"remaining_exits": remaining, "venue_room_usd": room}
    )
    risk = measure(
        snapshot,
        batch.policy,
        limits,
        settings.routes,
        exposures,
        schedules=remaining,
        venue_room_usd=room,
    )
    due = _record_exits(conn, w, book, facts, batch, now, holds)
    if risk.reasons:
        holds.extend(risk.reasons)
    # For ordinary virtual triggers the strategy exit handler has priority.
    # Independent loss, liquidation or surveillance holds always latch.
    critical = [
        r for r in risk.reasons if r not in ("stop_crossed", "unverified_exposure")
    ]
    if active and risk.get("pool_stress") > active.max_loss_usd:
        critical.append("release_loss_limit")
    if critical and not authorize(conn, w, now)["incident"]:
        advance(conn, w, now, incident=critical[0])
    holds.extend(critical)
    if active and not holds:
        govern(conn, w, active, facts.grants, now)
        batch, settings = prepare(conn, w, batch, settings, facts.grants, active, now)
    generation = authorize(conn, w, now)["generation"]
    if generation != snapshot.generation:
        snapshot = snapshot.model_copy(update={"generation": generation})
        batch = batch.model_copy(update={"snapshot": snapshot})
        runtime = runtime.model_copy(update={"snapshot": snapshot.snapshot_id})
    boundary = orders.Boundary(
        account=w.account,
        epoch=w.epoch,
        generation=generation,
        observed_ms=now,
        heartbeat_ms=now,
        nonce_ms=now,
        signer=w.signer,
        feed_ok=facts.feed_ok,
        no_foreign_orders=facts.no_foreign_orders,
        no_gaps=item.history_complete,
        reserve_for_protection=facts.reserve_for_protection,
        cross_leverage=facts.leverage,
        collateral=facts.collateral,
        positions=facts.positions,
        quotes={a: m.quote for a, m in markets.items() if m.quote},
        decisions=facts.grants,
        runtime=runtime,
    )
    decisions = orders.evaluate(conn, w.account, batch, settings) if not holds else ()
    frame = Frame(
        batch=batch,
        settings=settings,
        boundary=boundary,
        risk=risk,
        due=due,
        holds=tuple(dict.fromkeys(holds)),
        decisions=decisions,
    )
    event(
        conn,
        w.account,
        identity("monitor", item.identifier),
        "monitor",
        item.identifier,
        item.at_ms,
        now,
        {
            "risk": risk,
            "holds": frame.holds,
            "due": due,
            "close_signals": facts.closes,
            "snapshot": snapshot.snapshot_id,
            "candidates": tuple(i.intent_id for i in batch.intents),
            "decisions": decisions,
        },
    )
    return frame


def reserve(
    conn: sqlite3.Connection, w: Writer, frame: Frame, now: int
) -> orders.Reservation:
    if frame.holds or frame.due:
        raise Conflict("frame_held")
    return orders.reserve(
        conn,
        w,
        frame.batch,
        frame.settings,
        frame.boundary,
        now,
        expected=frame.decisions,
    )
