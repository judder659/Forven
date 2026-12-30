"""Reachable exit margin and mark-to-stop risk for the shared wallet."""

from __future__ import annotations

from collections import defaultdict
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, localcontext
from math import gcd

from forven.portfolio.models import Exposure, Market, PolicySnapshot, PortfolioSnapshot
from forven.portfolio.pool_models import CoinRisk, Limits, Measure, Risk, Route
from forven.portfolio.sizing import ONE, ZERO, positive


def price_grid(value: Decimal, decimals: int, *, up: bool) -> Decimal:
    """Round toward permitted IOC prices or away from the mark for adverse stops.

    Integer prices remain legal even above five digits. No float log10 at
    boundaries, and the magnitude of the price being rounded sets the grid.
    """
    price = positive(value)
    if type(decimals) is not int or not 0 <= decimals <= 6:
        raise ValueError("precision_unknown")
    places = min(6 - decimals, max(0, 4 - price.adjusted()))
    with localcontext() as ctx:
        ctx.prec = 96
        result = price.quantize(
            ONE.scaleb(-places), rounding=ROUND_CEILING if up else ROUND_FLOOR
        )
    return positive(result)


def forward_stop_risk(leg: Exposure, mark: Decimal) -> Decimal:
    sign = 1 if leg.side == "long" else -1
    basis = positive(mark)
    if leg.kind == "pending":
        basis = max(mark, leg.entry) if sign > 0 else min(mark, leg.entry)
    loss = max(ZERO, sign * (basis - leg.stop)) * leg.units + leg.remaining_cost_usd
    return max(loss, leg.reserved_risk_usd or ZERO) if leg.kind == "pending" else loss


def emergency_price(
    stop: Decimal, sign: int, limits: Limits, route: Route, gap: Decimal
) -> tuple[Decimal, Decimal]:
    trigger = price_grid(
        stop * (ONE - sign * max(limits.gap, gap)), route.size_decimals, up=sign < 0
    )
    fill = trigger * (ONE - sign * limits.stop_slip)
    return trigger, fill


def worst_fill(
    mark: Decimal, trigger_fill: Decimal, sign: int, route: Route
) -> Decimal:
    no_fill = mark * (ONE - sign * route.no_fill_move)
    if sign > 0:
        return min(trigger_fill, no_fill, route.lower_price or mark)
    return max(trigger_fill, no_fill)


def _remainder_safe(
    legs: list[Exposure],
    market: Market,
    low: Decimal,
    minimum: Decimal,
    schedules: dict[str, tuple[Decimal, ...]],
) -> bool:
    """Test all reachable net residues from planned exits, including zero-net departures.

    Use a sufficient lot-GCD bound for large books. If it cannot prove safety
    and the subset search is too large, hold rather than assuming safe netting.
    """
    choices = []
    common = 0
    for leg in legs:
        units = leg.units
        options = [int(units / market.step)]
        for delta in schedules.get(leg.key, ()):
            units -= delta
            if units < ZERO or units % market.step:
                return False
            options.append(int(units / market.step))
        if units:
            options.append(0)
        sign = 1 if leg.side == "long" else -1
        choices.append(tuple(sign * x for x in options))
        common = gcd(common, *options)
    if common * market.step * low >= minimum:
        return True
    reachable = {0}
    for values in choices:
        if len(reachable) * len(values) > 32_768:
            return False
        reachable = {x + y for x in reachable for y in values}
        if any(x and abs(x) * market.step * low < minimum for x in reachable):
            return False
    return True


def measure(
    snapshot: PortfolioSnapshot,
    policy: PolicySnapshot,
    limits: Limits,
    routes: tuple[Route, ...],
    legs: tuple[Exposure, ...],
    *,
    schedules: dict[str, tuple[Decimal, ...]] | None = None,
    held_usd: Decimal = ZERO,
    venue_room_usd: Decimal | None = None,
) -> Risk:
    """Include all open, residual and potentially sent units once, with no hedge credit for loss."""
    with localcontext() as ctx:
        ctx.prec = 96
        return _measure(
            snapshot,
            policy,
            limits,
            routes,
            legs,
            schedules or {},
            held_usd,
            venue_room_usd,
        )


def _measure(
    snapshot: PortfolioSnapshot,
    policy: PolicySnapshot,
    limits: Limits,
    routes: tuple[Route, ...],
    legs: tuple[Exposure, ...],
    schedules: dict[str, tuple[Decimal, ...]],
    held: Decimal,
    venue_room: Decimal | None,
) -> Risk:
    if held < ZERO:
        raise ValueError("negative_reservation")
    e = snapshot.equity_usd
    if venue_room is None:
        venue_room = e
    if not venue_room.is_finite() or not ZERO <= venue_room <= e:
        raise ValueError("collateral_invalid")
    markets = {m.asset: m for m in snapshot.markets}
    paths = {r.asset: r for r in routes}
    buckets: dict[str, list[Exposure]] = defaultdict(list)
    for leg in legs:
        buckets[leg.asset].append(leg)
    checks: list[Measure] = []
    coins = []
    reasons = []
    forward = stress = margin = gross = maintenance = ZERO
    initial = gap_loss = watcher_loss = ZERO
    downside: dict[str, Decimal] = {}
    for asset, book in sorted(buckets.items()):
        market = markets.get(asset)
        route = paths.get(asset)
        if market is None or route is None:
            reasons.append("route_unknown")
            continue
        if (
            market.revision != route.revision
            or market.step != ONE.scaleb(-route.size_decimals)
            or not route.margin_supported
            or not route.protection_verified
            or not route.recovery_verified
            or route.no_fill_move >= ONE
            or market.coin_leverage != market.coin_leverage.to_integral_value()
            or market.coin_leverage < ONE
            or market.coin_leverage > min(route.max_leverage, limits.leverage)
        ):
            reasons.append("route_unverified")
        if any(
            x.units % market.step or (x.kind != "pending" and not x.protected)
            for x in book
        ):
            reasons.append("unverified_exposure")
        if market.upper_price < market.mark:
            reasons.append("invalid_valuation")
        long = sum((x.units for x in book if x.side == "long"), ZERO)
        short = sum((x.units for x in book if x.side == "short"), ZERO)
        if long and short and not route.can_reopen:
            reasons.append("reopening_unverified")
        f = sum((forward_stop_risk(x, market.mark) for x in book), ZERO)
        exposure = ZERO
        triggers: dict[int, Decimal] = {}
        low = market.mark
        high = market.upper_price
        for side, sign in (("long", 1), ("short", -1)):
            same = [x for x in book if x.side == side]
            if not same:
                continue
            extreme = min if sign > 0 else max
            stop = extreme(x.stop for x in same)
            trigger, fill = emergency_price(
                stop, sign, limits, route, policy.gap_fraction
            )
            if (
                market.disaster_stop is not None
                and (market.mark - market.disaster_stop) * sign > 0
            ):
                trigger = extreme(trigger, market.disaster_stop)
                fill = trigger * (ONE - sign * limits.stop_slip)
            triggers[sign] = trigger
            adverse = worst_fill(market.mark, fill, sign, route)
            low = min(low, adverse)
            high = max(high, adverse)
            for x in same:
                basis = market.mark
                if x.kind == "pending":
                    basis = max(basis, x.entry) if sign > 0 else min(basis, x.entry)
                if sign * (market.mark - x.stop) <= ZERO:
                    reasons.append("stop_crossed")
                forward_loss = forward_stop_risk(x, market.mark)
                entry = (
                    max(ZERO, sign * (x.entry - x.stop)) * x.units
                    + x.remaining_cost_usd
                )
                if x.kind == "pending":
                    entry = max(entry, x.reserved_risk_usd or ZERO)
                initial += entry
                # Incumbent group, gap and watcher budgets remain independently
                # binding even if the candidate pool stress model is less severe.
                loss = max(entry, forward_loss)
                downside[x.key] = loss
                notional = x.units * max(x.entry, market.upper_price)
                gap_loss += loss + notional * policy.gap_fraction
                watcher_loss += max(
                    loss + notional * policy.watcher_fraction,
                    x.units * max(ZERO, sign * (market.mark - market.disaster_stop))
                    + x.remaining_cost_usd
                    if market.disaster_stop is not None
                    else ZERO,
                )
                if not route.cross:
                    # A 1x position must survive liquidation on its own at the
                    # adverse stop fill, even when opposite legs currently net.
                    basis_margin = x.units * x.entry
                    local_loss = (
                        x.units * max(ZERO, sign * (x.entry - adverse))
                        + x.remaining_cost_usd
                    )
                    if (
                        local_loss + x.units * adverse * route.maintenance
                        >= basis_margin
                    ):
                        reasons.append("isolated_liquidation_buffer")
                exposure += max(
                    forward_loss,
                    x.units * max(ZERO, sign * (basis - adverse))
                    + x.remaining_cost_usd,
                )
        minimum = max(market.minimum_usd, limits.exit_min)
        # Any nonempty IOC can return exactly one lot. If that lot falls
        # below the floor the route needs a separately tested recovery path.
        if market.step * low < minimum and not route.partial_recovery:
            reasons.append("partial_recovery_unverified")
        if not _remainder_safe(book, market, low, minimum, schedules):
            reasons.append("unprotectable_net")
        worst = max(long, short) * high
        gross_coin = (long + short) * market.upper_price
        # The worst side can be reached even if the current exchange position is flat.
        need = worst / market.coin_leverage
        coins.append(
            CoinRisk(
                asset=asset,
                long_units=long,
                short_units=short,
                signed_units=long - short,
                forward=f,
                stress=exposure,
                margin=need,
                gross=gross_coin,
                leverage=market.coin_leverage,
                long_trigger=triggers.get(1),
                short_trigger=triggers.get(-1),
            )
        )
        checks.extend(
            (
                Measure(name=f"coin_forward:{asset}", used=f, limit=e * limits.coin),
                Measure(
                    name=f"coin_stress:{asset}",
                    used=exposure,
                    limit=e * limits.emergency,
                ),
                Measure(
                    name=f"coin_exposure:{asset}",
                    used=worst,
                    limit=min(
                        route.max_notional,
                        policy.signed_asset_usd,
                        e * limits.asset_notional,
                    ),
                ),
            )
        )
        forward += f
        stress += exposure
        margin += need
        maintenance += worst * route.maintenance
        gross += gross_coin
    day = max(snapshot.daily_floor_usd, snapshot.start_usd * (ONE - limits.day_loss))
    peak = max(
        snapshot.drawdown_floor_usd, snapshot.high_water_usd * (ONE - limits.drawdown)
    )
    checks.extend(
        (
            Measure(
                name="active_entry_budget",
                used=initial,
                limit=min(
                    policy.total_usd * policy.drawdown_scale, e * limits.open_risk
                ),
            ),
            Measure(name="active_gap", used=gap_loss, limit=policy.stress_usd),
            Measure(name="active_watcher", used=watcher_loss, limit=policy.stress_usd),
            Measure(
                name="forward",
                used=forward,
                limit=min(policy.total_usd, e * limits.open_risk),
            ),
            Measure(
                name="pool_stress",
                used=stress + held,
                limit=min(policy.stress_usd, policy.total_usd, e * limits.total),
            ),
            Measure(name="daily_room", used=stress, limit=max(ZERO, e - day)),
            Measure(name="drawdown_room", used=stress, limit=max(ZERO, e - peak)),
            Measure(
                name="margin",
                used=margin,
                limit=min(
                    policy.margin_usd,
                    limits.margin * max(ZERO, e - stress),
                    max(ZERO, venue_room - stress),
                ),
            ),
            Measure(name="maintenance", used=maintenance + stress, limit=e),
            # Gross is a conservative upper bound on any group or effective exposure.
            Measure(
                name="gross",
                used=gross,
                limit=min(policy.gross_usd, limits.gross_notional * e),
            ),
        )
    )
    for pool in policy.pools:
        use = sum(
            (
                downside[x.key]
                for x in legs
                if x.key in downside and getattr(x, pool.dimension) == pool.value
            ),
            ZERO,
        )
        checks.append(Measure(name=pool.key, used=use, limit=pool.limit_usd))
    if e <= max(day, peak):
        reasons.append("loss_halt")
    if maintenance + stress >= e:
        reasons.append("liquidation_buffer")
    reasons.extend(x.name for x in checks if x.excess)
    return Risk(
        coins=tuple(coins), checks=tuple(checks), reasons=tuple(dict.fromkeys(reasons))
    )
