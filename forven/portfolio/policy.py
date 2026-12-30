"""Profile-compatible sizing and research-only portfolio policy rules."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from forven.portfolio.models import EntryIntent, PolicySnapshot, PortfolioSnapshot
from forven.portfolio.sizing import ONE, ZERO, decimal, positive


def capital_reference(policy: PolicySnapshot, equity: Decimal) -> Decimal:
    if not policy.approval or not policy.reference_fraction or not policy.reference_usd:
        raise ValueError("policy_missing")
    return min(policy.reference_usd, positive(equity) * policy.reference_fraction)


def profile_units(
    policy: PolicySnapshot,
    snapshot: PortfolioSnapshot,
    *,
    controls: dict[str, Any],
    price: Decimal,
    leverage: Decimal,
    stop_distance: Decimal | None,
    closed_gross: tuple[float, ...],
    occupied_usd: Decimal,
    legs: int = 1,
) -> tuple[Decimal, Decimal]:
    """Use the existing, validated sizing semantics on a reviewed capital reference."""
    from forven.strategies import sizing

    if policy.scope != snapshot.scope or legs < 1 or occupied_usd < ZERO:
        raise ValueError("invalid_profile_scope")
    capital = capital_reference(policy, snapshot.equity_usd) / legs
    validated = sizing.normalize_execution_controls(controls)
    # The kernel represents an explicit full profile without exits as None.
    if validated is None and controls.get("sizing_mode") == "full":
        validated = {"sizing_mode": "full"}
    if not validated or controls.get("sizing_mode") != validated["sizing_mode"]:
        raise ValueError("contract_unknown")
    fraction = sizing.size_fraction(
        validated,
        float(positive(stop_distance)) if stop_distance is not None else None,
        leverage=float(positive(leverage)),
        initial_capital=float(capital),
        current_equity=float(capital),
        closed_gross=list(closed_gross),
    )
    requested = max(ZERO, min(decimal(fraction) * capital, capital - occupied_usd))
    return capital, requested * leverage / positive(price)


def ranked(
    intents: tuple[EntryIntent, ...], policy: PolicySnapshot
) -> list[EntryIntent]:
    def key(intent: EntryIntent) -> tuple[Decimal, int, str]:
        advantage = ZERO
        if policy.ranking == "evidence" and intent.verified_costs:
            advantage = (
                (intent.evidence_score or ZERO)
                - (intent.uncertainty or ZERO)
                + (intent.diversification or ZERO)
            )
        return -advantage, intent.known_ms, intent.intent_id

    return sorted(intents, key=key)


def drawdown_scale(
    prior: Decimal,
    drawdown: Decimal,
    *,
    reduce_at: Decimal,
    recover_below: Decimal,
    floor: Decimal,
    recovery_step: Decimal,
    halted: bool,
) -> Decimal:
    """Only verified, consecutive snapshots may advance a replay's recovery."""
    if not (
        ZERO <= recover_below < reduce_at <= ONE
        and ZERO < floor <= ONE
        and ZERO < recovery_step <= ONE
        and ZERO <= prior <= ONE
        and drawdown >= ZERO
    ):
        raise ValueError("invalid_drawdown_rule")
    if halted:
        return ZERO
    if drawdown >= reduce_at:
        return min(floor, prior)
    if drawdown <= recover_below:
        return min(ONE, prior + recovery_step)
    return prior
