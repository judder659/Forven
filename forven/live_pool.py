"""One deterministic shared-wallet decision for paper, capture, replay and the order guard.

This module has no account access. It never executes an order. Every input
must be a point-in-time fact from the caller. Dollar amounts are unrounded.
"""

from __future__ import annotations

from decimal import Decimal, localcontext
from fractions import Fraction

from forven.portfolio.models import (
    Batch,
    EntryIntent,
    Exposure,
    Market,
    PolicySnapshot,
    PortfolioSnapshot,
    identity,
)
from forven.portfolio.pool_models import (
    Decision,
    Fit,
    Limits,
    Preference,
    Route,
    Settings,
    Size,
    Terms,
)
from forven.portfolio.pool_risk import (
    emergency_price,
    forward_stop_risk,
    measure,
    price_grid,
    worst_fill,
)
from forven.portfolio.sizing import ONE, ZERO, decimal, floor_lots, positive
from forven.portfolio.snapshot import issues
from forven.strategies.sizing import kelly_fraction

__all__ = ["admit", "collar", "forward_stop_risk", "plan_order", "sizing_amount"]


def sizing_amount(equity: Decimal, limits: Limits) -> Decimal:
    e = positive(equity)
    return min(e * limits.basis_cap, max(limits.anchor, e * limits.share))


def collar(distance: Decimal) -> Decimal:
    return min(Decimal(".02"), max(Decimal(".001"), positive(distance) / 10))


def risk_notional(
    basis: Decimal, leverage: Decimal, reference: Decimal, distance: Decimal, risk: Decimal,
) -> Fraction:
    """One rational sizing rule for the historical preview and live plan."""
    capital = Fraction(positive(basis))
    return min(
        capital * Fraction(positive(leverage)),
        capital * Fraction(positive(risk)) * Fraction(positive(reference)) / Fraction(positive(distance)),
    )


def tier_units(requested: Fraction, tier: Decimal, step: Decimal) -> Decimal:
    return positive(step) * ((requested * Fraction(positive(tier))) // Fraction(step))


def _base(
    intent: EntryIntent,
    terms: Terms,
    snapshot: PortfolioSnapshot,
    limits: Limits,
    route: Route,
    market: Market,
) -> tuple[Decimal, Fraction, Decimal, Decimal, Decimal | None]:
    c = terms.contract
    price = terms.reference
    sign = 1 if intent.side == "long" else -1
    if (
        intent.scope != snapshot.scope
        or c.key != (intent.strategy_id, intent.result_revision)
        or c.mode != intent.sizing_mode
        or c.legs != 1
        or c.known_ms > intent.known_ms
    ):
        raise ValueError("contract_mismatch")
    if (
        market.asset != intent.asset
        or route.asset != intent.asset
        or route.revision != market.revision
        or route.revision != intent.metadata_revision
        or market.step != ONE.scaleb(-route.size_decimals)
    ):
        raise ValueError("metadata_mismatch")
    if (
        not intent.verified_costs
        or not route.protection_verified
        or not route.recovery_verified
        or not route.margin_supported
        or not route.no_fill_move < ONE
    ):
        raise ValueError("route_unverified")
    if not market.quote or not market.quote.actionable:
        raise ValueError("quote_unknown")
    if intent.leverage > limits.leverage or intent.leverage > route.max_leverage:
        raise ValueError("strategy_leverage")
    if market.coin_leverage not in (terms.compatible_leverages or (intent.leverage,)):
        raise ValueError("leverage_incompatible")
    if any(sign * (x - intent.stop) <= ZERO for x in (price, market.mark)):
        raise ValueError("invalid_stop")
    distance = abs(price - intent.stop)
    if c.mode == "atr":
        if (
            intent.atr
            and intent.atr_ms is not None
            and intent.atr_ms <= intent.cutoff_ms
        ):
            distance = intent.atr * positive(c.atr_stop_multiplier)
        elif intent.atr is None and terms.atr_fallback:
            distance = terms.atr_fallback * price
        else:
            raise ValueError("atr_unavailable")
        if price_grid(
            price - sign * distance, route.size_decimals, up=sign < 0
        ) != price_grid(intent.stop, route.size_decimals, up=sign < 0):
            raise ValueError("atr_stop_changed")
    basis = sizing_amount(snapshot.equity_usd, limits)
    # Divide into lots only once. Rational arithmetic avoids rounding an exact
    # lot down on a repeating decimal risk fraction.
    notional = Fraction(basis) * Fraction(intent.leverage)
    if c.mode == "fixed":
        if terms.tested_equity is None:
            raise ValueError("tested_equity_unknown")
        basis = terms.tested_equity
        notional = Fraction(min(positive(c.fixed_size), basis)) * Fraction(
            intent.leverage
        )
    elif c.mode in ("fraction", "atr"):
        notional = risk_notional(basis, intent.leverage, price, distance, positive(c.risk_per_trade))
    elif c.mode == "kelly":
        if terms.closes is None or not c.kelly_lookback:
            raise ValueError("kelly_state_unknown")
        k = decimal(kelly_fraction([float(r) for r in terms.closes], c.kelly_lookback))
        notional *= Fraction(min(ONE, k * positive(c.kelly_multiplier)))
    if not notional:
        raise ValueError("zero_contract_size")
    limit = price_grid(
        price * (ONE + sign * min(limits.max_ioc, collar(distance / price))),
        route.size_decimals,
        up=sign < 0,
    )
    stop = price_grid(intent.stop, route.size_decimals, up=sign < 0)
    target = (
        price_grid(intent.target, route.size_decimals, up=sign < 0)
        if intent.target is not None
        else None
    )
    if sign * (limit - stop) <= ZERO or sign * (market.mark - stop) <= ZERO:
        raise ValueError("stop_crossed")
    if (
        target is not None
        and min(sign * (target - x) for x in (limit, market.mark)) <= ZERO
    ):
        raise ValueError("target_crossed")
    if sign < 0 and not target and not terms.exit_low:
        raise ValueError("short_exit_unknown")
    if terms.exit_low and terms.exit_low > price:
        raise ValueError("invalid_exit_bound")
    if market.upper_price < max(price, market.mark, limit, market.quote.ask):
        raise ValueError("valuation_unknown")
    if (sign > 0 and market.quote.ask > limit) or (
        sign < 0 and market.quote.bid < limit
    ):
        raise ValueError("outside_collar")
    return basis, notional / Fraction(price), limit, stop, target


def _exposure(i: EntryIntent, m: Market, size: Size) -> Exposure:
    return Exposure(
        key=i.intent_id,
        asset=i.asset,
        side=i.side,
        strategy_id=i.strategy_id,
        family=i.family,
        cluster=i.cluster,
        stage=i.stage,
        kind="pending",
        units=size.units,
        entry=size.limit,
        stop=size.stop,
        margin_usd=size.units * m.upper_price / m.coin_leverage,
        remaining_cost_usd=size.cost_per_unit * size.units,
        protected=False,
        reservation_id=i.intent_id,
        reserved_risk_usd=size.forward,
    )


def _size(
    i: EntryIntent,
    t: Terms,
    s: PortfolioSnapshot,
    p: PolicySnapshot,
    lim: Limits,
    r: Route,
    m: Market,
    base: tuple[Decimal, Fraction, Decimal, Decimal, Decimal | None],
    tier: Decimal,
) -> Size:
    basis, requested, limit, stop, target = base
    sign = 1 if i.side == "long" else -1
    units = tier_units(requested, tier, m.step)
    raw = Decimal(requested.numerator) * tier / Decimal(requested.denominator)
    cost = i.fees_per_unit + i.slip_per_unit + i.funding_per_unit
    low = min(t.reference, limit, m.mark)
    entry = low * units
    min_entry = max(m.minimum_usd, lim.entry_min)
    min_exit = max(m.minimum_usd, lim.exit_min)
    _, fill = emergency_price(stop, sign, lim, r, p.gap_fraction)
    extreme = worst_fill(m.mark, fill, sign, r)
    lower = min(low, stop, target or low, t.exit_low or low, extreme)
    if r.lower_price:
        lower = min(lower, r.lower_price)
    partials = tuple(floor_lots(units * f, m.step) for f in t.partial_exits)
    exits = (*partials, units - sum(partials, ZERO))
    exit_value = min(exits) * lower
    price_loss = abs(limit - stop) * units
    forward = price_loss + cost * units
    stress = max(forward, (sign * (limit - extreme) + cost) * units)
    blockers = []
    if entry < min_entry:
        blockers.append("minimum_entry")
    if exit_value < min_exit:
        blockers.append("minimum_exit")
    if t.units_cap is not None and units > t.units_cap:
        blockers.append("validated_size")
    if units * m.upper_price > min(
        i.strategy_cap_usd, s.equity_usd * lim.order_notional, r.max_notional
    ):
        blockers.append("notional_ceiling")
    if price_loss > s.equity_usd * lim.initial or forward > min(
        p.per_order_usd, t.risk_cap_usd or p.per_order_usd
    ):
        blockers.append("initial_risk")
    if not m.quote or units > min(
        i.liquidity_units, m.quote.ask_units if sign > 0 else m.quote.bid_units
    ):
        blockers.append("insufficient_depth")
    size = Size(
        tier=tier,
        units=units,
        requested=raw,
        basis=basis,
        notional=entry,
        exit_notional=exit_value,
        limit=limit,
        stop=stop,
        target=target,
        cost_per_unit=cost,
        initial=price_loss,
        forward=forward,
        stress=stress,
        min_entry=min_entry,
        min_exit=min_exit,
        exits=exits,
    )
    if units:
        solo = measure(
            s, p, lim, (r,), (_exposure(i, m, size),), schedules={i.intent_id: exits}
        )
        blockers.extend(
            code
            for code in solo.reasons
            if code != "unprotectable_net" or exit_value >= min_exit
        )
        stress = solo.get("pool_stress")
    return size.model_copy(
        update={"blockers": tuple(dict.fromkeys(blockers)), "stress": stress}
    )


def plan_order(
    intent: EntryIntent,
    terms: Terms,
    snapshot: PortfolioSnapshot,
    policy: PolicySnapshot,
    limits: Limits,
    route: Route,
) -> Fit:
    """Compute normal size first, then measure all *validated* tiers against an empty book."""
    i, t, s, p = intent, terms, snapshot, policy
    market = next((m for m in s.markets if m.asset == i.asset), None)
    if not market or s.scope != p.scope or s.scope.book != "main" or not p.approval:
        return Fit(status="unknown", reasons=("order_context_unknown",))
    if (
        not p.effective_ms <= s.as_of_ms < p.expires_ms
        or i.cost_revision != p.cost_revision
        or not i.bar_ms <= i.cutoff_ms <= i.known_ms <= s.as_of_ms < i.expires_ms
        or not 0 <= s.as_of_ms - market.at_ms <= p.max_age_ms
        or not market.quote
        or not market.quote.at_ms <= market.quote.received_ms <= s.as_of_ms
        or s.as_of_ms - market.quote.at_ms > p.max_age_ms
    ):
        return Fit(status="unknown", reasons=("stale_order_inputs",))
    try:
        with localcontext() as ctx:
            ctx.prec = 96
            base = _base(i, t, s, limits, route, market)
            normal = _size(i, t, s, p, limits, route, market, base, ONE)
            trials = tuple(
                _size(i, t, s, p, limits, route, market, base, x) for x in t.tiers
            )
    except (ValueError, ArithmeticError) as exc:
        reason = (
            str(exc)
            if isinstance(exc, ValueError) and str(exc).isidentifier()
            else "invalid_order_inputs"
        )
        return Fit(status="unknown", reasons=(reason,))
    viable = [x for x in trials if not x.blockers and x.units < normal.units]
    status = "neither" if normal.blockers else "trial" if viable else "normal_only"
    selected = None
    reasons = normal.blockers
    if not reasons:
        if t.stage == "normal":
            selected = normal
        elif t.stage == "trial":
            selected = next((x for x in viable if x.tier == t.pinned), None)
            if not selected:
                reasons = ("pinned_tier_unavailable",)
        elif viable:
            if t.stage == "exception":
                reasons = ("exception_no_longer_needed",)
            else:
                selected = viable[0]
        else:
            permitted = bool(trials) and all(
                set(x.blockers) <= {"minimum_entry", "minimum_exit"} for x in trials
            )
            if t.stage == "exception" and permitted:
                selected = normal
            else:
                reasons = ("normal_only" if permitted else "no_validated_trial",)
    return Fit(
        status=status, normal=normal, trials=trials, selected=selected, reasons=reasons
    )


def priority(signal: EntryIntent) -> tuple[int, str, str]:
    return signal.bar_ms, identity(signal.bar_ms, signal.strategy_id), signal.intent_id


def _batch_issues(batch: Batch, routes: tuple[Route, ...]) -> tuple[str, ...]:
    snapshot = batch.snapshot
    reasons = list(issues(batch))
    if batch.policy.require_slots:
        reasons.append("slot_policy_incompatible")
    if snapshot.scope.book != "main" or snapshot.scope.network == "unknown":
        reasons.append("unsupported_scope")
    if snapshot.high_water_usd < snapshot.equity_usd:
        reasons.append("peak_unverified")
    if len({r.asset for r in routes}) != len(routes):
        reasons.append("conflicting_routes")
    # A nonzero fraction of one lot is a reconciliation failure too.
    for v in snapshot.positions:
        expected = sum(
            (
                x.units * (1 if x.side == "long" else -1)
                for x in snapshot.exposures
                if x.kind != "pending" and x.asset == v.asset
            ),
            ZERO,
        )
        if v.signed_units != expected:
            reasons.append("position_mismatch")
    return tuple(dict.fromkeys(reasons))


def admit(
    batch: Batch,
    settings: Settings,
    *,
    held_usd: Decimal = ZERO,
    preference: Preference | None = None,
) -> tuple[Decision, ...]:
    """Admit in deterministic order. A refusal never mutates the next candidate's inputs."""
    batch = Batch.model_validate(batch)
    settings = Settings.model_validate(settings)
    with localcontext() as ctx:
        ctx.prec = 96
        if preference:
            preference = Preference.model_validate(preference)
            if not preference.active(batch.snapshot.as_of_ms):
                preference = None
        return _admit(batch, settings, decimal(held_usd), preference)


def _admit(
    batch: Batch, settings: Settings, held: Decimal, preference: Preference | None
) -> tuple[Decision, ...]:
    s, p, limits = batch.snapshot, batch.policy, settings.limits
    legs = s.exposures
    schedules = dict(settings.remaining_exits)
    markets = {m.asset: m for m in s.markets}
    routes = {r.asset: r for r in settings.routes}
    problems = _batch_issues(batch, settings.routes)
    existing = {x.key: x.units for x in legs}
    if any(
        k not in existing or not steps or sum(steps, ZERO) != existing[k]
        for k, steps in schedules.items()
    ):
        problems = (*problems, "exit_schedule_changed")
    if held < ZERO:
        raise ValueError("negative_reservation")
    base_hold = held
    if preference:
        held += preference.cap_usd
    book = measure(
        s,
        p,
        limits,
        settings.routes,
        legs,
        schedules=schedules,
        held_usd=held,
        venue_room_usd=settings.venue_room_usd,
    )
    decisions = []
    winners: list[str] = []
    snapshot_id, policy_id = s.snapshot_id, identity(p, limits)
    deadline = min(
        batch.deadline_ms,
        p.expires_ms,
        *(x.as_of_ms + p.max_age_ms for x in s.sources),
        *(m.at_ms + p.max_age_ms for m in s.markets),
        *(m.quote.at_ms + p.max_age_ms for m in s.markets if m.quote),
    )
    for rank, i in enumerate(sorted(batch.intents, key=priority), 1):
        if (
            preference
            and held > base_hold
            and preference.applies(i.strategy_id, i.result_revision, i.asset)
        ):
            held = base_hold
            book = measure(
                s,
                p,
                limits,
                settings.routes,
                legs,
                schedules=schedules,
                held_usd=held,
                venue_room_usd=settings.venue_room_usd,
            )
        t = settings.requests.get(i.intent_id)
        route = routes.get(i.asset)
        if not t or not route:
            fit = Fit(
                status="unknown",
                reasons=("terms_missing" if not t else "route_unknown",),
            )
        else:
            fit = plan_order(i, t, s, p, limits, route)
        reasons = list(problems)
        reasons.extend(book.reasons)
        if i.gate:
            reasons.append(i.gate)
        if i.source != "scanner":
            reasons.append("separate_order_permission_required")
        if any(x.strategy_id == i.strategy_id and x.asset == i.asset for x in legs):
            reasons.append("position_open")
        reasons.extend(fit.reasons)
        size = fit.selected
        result = "unknown" if problems or fit.status == "unknown" else "blocked"
        before = after = book
        prior = tuple(winners)
        if size and not reasons:
            proposed = (*legs, _exposure(i, markets[i.asset], size))
            exits = {**schedules, i.intent_id: size.exits}
            after = measure(
                s,
                p,
                limits,
                settings.routes,
                proposed,
                schedules=exits,
                held_usd=held,
                venue_room_usd=settings.venue_room_usd,
            )
            reasons.extend(after.reasons)
            # Immediate orders share one executable side of the observed book.
            # An opposite virtual leg may net later but cannot fund this IOC.
            q = markets[i.asset].quote
            same_side = sum(
                (
                    x.units
                    for x in proposed
                    if x.asset == i.asset and x.side == i.side and x.kind == "pending"
                ),
                ZERO,
            )
            if not q or same_side > min(
                i.liquidity_units, q.ask_units if i.side == "long" else q.bid_units
            ):
                reasons.append("depth_consumed")
            # Include all strategy legs, even across coins and in-flight positions.
            occupied = sum(
                (
                    x.units * markets[x.asset].upper_price
                    for x in proposed
                    if x.strategy_id == i.strategy_id
                ),
                ZERO,
            )
            if occupied > i.strategy_cap_usd:
                reasons.append("strategy_ceiling")
            long = sum(
                (x.units for x in legs if x.asset == i.asset and x.side == "long"), ZERO
            )
            short = sum(
                (x.units for x in legs if x.asset == i.asset and x.side == "short"),
                ZERO,
            )
            old_net = long - short
            net = old_net + size.units * (1 if i.side == "long" else -1)
            # The venue may fill pending orders in any order and in
            # one-lot increments. A nominally flat batch can reverse while
            # another leg is partially filled.
            pending_sides = {
                x.side for x in proposed if x.asset == i.asset and x.kind == "pending"
            }
            adverse = sum(
                (
                    x.units
                    for x in proposed
                    if x.asset == i.asset and x.kind == "pending" and x.side != i.side
                ),
                ZERO,
            )
            resting = sum(
                (
                    x.units * (1 if x.side == "long" else -1)
                    for x in proposed
                    if x.asset == i.asset and x.kind != "pending"
                ),
                ZERO,
            )
            signed = 1 if i.side == "long" else -1
            cross_possible = (
                signed * resting < 0
                and size.units > abs(resting)
                or len(pending_sides) > 1
                and max(size.units, adverse) > markets[i.asset].step
            )
            if (
                (old_net * net < ZERO or cross_possible)
                and route
                and not route.reversal_verified
            ):
                reasons.append("reversal_unverified")
            if reasons:
                result = "skipped"
            else:
                result = "accepted"
                book, legs, schedules = after, proposed, exits
                winners.append(i.intent_id)
        decisions.append(
            Decision(
                snapshot=snapshot_id,
                policy=policy_id,
                intent=i.intent_id,
                strategy=i.strategy_id,
                asset=i.asset,
                side=i.side,
                source=i.source,
                bar_ms=i.bar_ms,
                rank=rank,
                fit=fit,
                before=before,
                after=after,
                status=result,
                reasons=tuple(dict.fromkeys(reasons)),
                competitors=prior,
                terms_digest=identity(i, t, route),
                reservation=preference.key if preference else None,
                held_usd=held,
                expires_ms=min(deadline, i.expires_ms),
            )
        )
    return tuple(decisions)
