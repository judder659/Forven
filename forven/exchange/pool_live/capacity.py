"""Explain initial fit against a quiet venue account. Never emit an order or a grant.

A static size preview can exclude a candidate, never authorize it. A new signal
has to satisfy the real book and all current constraints in the live path.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Literal

from forven.exchange.pool_live import authority as auth, signals
from forven.exchange.pool_live.facts import AccountView
from forven.live_pool import plan_order
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import (
    Frozen,
    Key,
    Millis,
    PortfolioSnapshot,
    Positive,
    Side,
)
from forven.portfolio.pool_models import Fit
from forven.portfolio.sizing import ONE


class Estimate(Frozen):
    strategy: Key
    asset: Key
    side: Side
    reference: Positive
    atr: Positive | None
    fit: Fit
    holds: tuple[Key, ...]
    eligibility: Literal["trial", "normal_only", "paper"]


class Survey(Frozen):
    release: auth.Digest
    observation: auth.Digest
    equity: Positive
    at_ms: Millis
    holds: tuple[Key, ...]
    directions: tuple[Estimate, ...]
    activation_allowed: Literal[False] = False

    def eligible(self) -> dict[str, str]:
        if self.holds:
            raise Conflict("initial_account_held")
        status = {}
        for row in self.directions:
            if row.eligibility == "paper":
                raise Conflict("initial_size_unavailable")
            if row.strategy not in status or row.eligibility == "normal_only":
                status[row.strategy] = row.eligibility
        return status


def _estimate(
    m: auth.Mandate,
    c: auth.Candidate,
    v: AccountView,
    s: PortfolioSnapshot,
    funds: Decimal,
    side: Side,
) -> Estimate:
    spec = c.tracking
    asset = spec.asset
    market = v.markets[asset]
    price = market.mark
    # Scale the explicitly reviewed ATR scenario. This is a feasibility test
    # at the mark, never a substitute for the actual bar ATR or closing price.
    atr = c.template.atr
    if atr is not None:
        atr = atr * price / c.terms.reference
    now = v.at_ms
    route = next(r for r in m.routes if r.asset == asset)
    try:
        i, t = signals.order_at(
            c, v, side, price, atr, now, now, now, now + m.max_mark_age_ms
        )
        if t.contract.mode == "kelly":
            t = t.model_copy(update={"closes": tuple(t.contract.seed())})
        fit = plan_order(i, t, s, m.policy, m.limits, route)
    except (ArithmeticError, ValueError):
        fit = Fit(status="unknown", reasons=("unverified_size_inputs",))
    holds = []
    tier = fit.selected
    allowed_exception = (
        fit.status == "normal_only"
        and fit.reasons == ("normal_only",)
        and c.access.exception_allowed
        and bool(fit.trials)
    )
    if allowed_exception:
        tier = fit.normal
    if tier is None:
        holds.extend(fit.reasons or ("initial_size_unavailable",))
    else:
        if tier.tier < ONE and tier.tier not in c.access.authorized_tiers:
            holds.append("trial_tier_unapproved")
        if tier.stress > min(
            m.proposal.max_loss_usd, s.equity_usd * m.proposal.stress_fraction
        ):
            holds.append("pilot_loss_cap")
        cap = v.capacity[asset]
        units, balance = (
            (cap.buy, cap.long_usd) if side == "long" else (cap.sell, cap.short_usd)
        )
        if tier.units > units:
            holds.append("venue_size_limit")
        if tier.units * market.upper_price / market.coin_leverage > min(balance, funds):
            holds.append("venue_margin_limit")
    return Estimate(
        strategy=spec.strategy,
        asset=asset,
        side=side,
        reference=price,
        atr=atr,
        fit=fit,
        holds=tuple(holds),
        eligibility="paper"
        if holds
        else "normal_only"
        if allowed_exception
        else "trial",
    )


def survey(m: auth.Mandate, v: AccountView) -> Survey:
    p = m.proposal
    keys = set(p.routes)
    if (
        v.account != p.account
        or (v.account_mode == "unified") != (p.venue == "hyperliquid_unified")
        or v.isolated != tuple(sorted(r.asset for r in m.routes if not r.cross))
        or any(
            set(z) != keys
            for z in (v.instruments, v.markets, v.positions, v.leverage, v.capacity)
        )
        or not set(v.liquidation) <= keys
        or not v.started_ms <= v.at_ms <= v.started_ms + m.max_mark_age_ms
        or not 0 <= v.at_ms - v.venue_ms <= m.max_mark_age_ms
    ):
        raise Conflict("unexpected_account_observation")
    equity = v.collateral.equity
    funds = v.collateral.capacity(
        v.account, v.at_ms, equity, v.positions, v.marks, v.leverage
    )
    holds = []
    if (
        any(v.positions.values())
        or v.orders
        or v.working
        or v.order_oids
        or any(v.liquidation.values())
    ):
        holds.append("flat_account_required")
    if not p.min_equity <= equity <= p.max_equity:
        holds.append("outside_evaluated_balance")
    if v.leverage != p.leverage:
        holds.append("leverage_incompatible")
    if v.taker_bps > m.max_fee_bps or v.taker_bps * 2 > p.max_cost_bps:
        holds.append("fee_limit")
    if v.remaining < m.protective_budget + 1:
        holds.append("protection_capacity")
    for r in m.routes:
        coin = r.asset
        v.instruments[coin].check(r)
        mk = v.markets[coin]
        if (
            mk.asset != coin
            or mk.revision != r.revision
            or mk.minimum_usd < 10
            or mk.coin_leverage != v.leverage[coin]
            or not mk.quote
            or not 0 <= v.at_ms - mk.quote.at_ms <= m.max_mark_age_ms
            or not 0 <= v.at_ms - mk.at_ms <= m.max_mark_age_ms
        ):
            raise Conflict("market_inputs_changed")
    snap = PortfolioSnapshot(
        scope=m.policy.scope,
        as_of_ms=v.at_ms,
        generation=0,
        equity_usd=equity,
        start_usd=equity,
        high_water_usd=equity,
        daily_floor_usd=equity * (ONE - m.limits.day_loss),
        drawdown_floor_usd=equity * (ONE - m.limits.drawdown),
        halted=True,
        reconciled=False,
        exits_verified=False,
        sources=(),
        markets=tuple(v.markets.values()),
        positions=(),
        exposures=(),
        correlation_known=False,
    )
    return Survey(
        release=p.key,
        observation=v.key,
        equity=equity,
        at_ms=v.at_ms,
        holds=tuple(holds),
        directions=tuple(
            _estimate(m, c, v, snap, funds, side)
            for c in m.cohort
            for side in (c.directions or (c.template.side,))
        ),
    )
