"""Side-effect-free sizing and policy illustrations for the operator dashboard."""

from __future__ import annotations

import json
from decimal import ROUND_CEILING, Decimal, localcontext
from functools import lru_cache
from typing import Annotated, Literal

from pydantic import Field

from forven.live_pool import admit, sizing_amount
from forven.portfolio.models import Batch, Fraction, Frozen, Key, Positive, identity
from forven.portfolio.pool_example import competition, example
from forven.portfolio.pool_models import Decision, Limits, Settings
from forven.portfolio.pool_paper import PaperPolicy
from forven.portfolio.sizing import fmt


class Scenario(Frozen):
    equity: Annotated[Positive, Field(ge=Decimal(".01"), le=Decimal(100_000_000))]
    fraction: Fraction
    side: Literal["long", "short"] = "long"


class PreviewRequest(Frozen):
    scope_id: Key
    scenario: Scenario
    policy: PaperPolicy | None = None
    limits: Limits | None = None


class ExactRequest(Frozen):
    batch: Batch
    settings: Settings


def exact(body: ExactRequest) -> dict:
    if body.batch.snapshot.scope.network != "simulation" or body.batch.mode not in (
        "paper",
        "replay",
        "shadow",
    ):
        raise ValueError("offline_preview_only")
    results = admit(body.batch, body.settings)
    return {
        "version": 1,
        "scope_id": body.batch.snapshot.scope.key,
        "at_ms": body.batch.snapshot.as_of_ms,
        "decisions": [{"id": r.key, **r.model_dump(mode="json")} for r in results],
        "activation_allowed": False,
    }


def _at(s: Scenario, limits: Limits, equity: Decimal) -> Decision:
    b, config = example(equity, s.fraction, side=s.side, limits=limits)
    return admit(b, config)[0]


def funding_point(s: Scenario, limits: Limits, decision: Decision) -> str | None:
    """Invert this fixture's exact grid and all three basis segments. Confirm adjacent cents.

    Never project this calculation onto fixed, path-dependent or live contracts.
    Unknown or non-monotone fit at a candidate breakpoint suppresses the hint.
    """
    if decision.fit.status not in ("normal_only", "neither") or not decision.fit.trials:
        return None
    with localcontext() as ctx:
        ctx.prec = 96
        # Obtain the minimum valuations per lot from the same pricing path.
        sample = _at(s, limits, Decimal("1000000")).fit.normal
        if not sample or not sample.units:
            return None
        dollars = Decimal("100000")
        step = Decimal(".00001")
        entry = sample.notional / sample.units * step
        exit_value = sample.exit_notional / sample.units * step
        lots = max(
            sample.min_entry / entry, sample.min_exit / exit_value
        ).to_integral_value(rounding=ROUND_CEILING)
        tier = max(x.tier for x in decision.fit.trials)
        basis = lots * step * dollars / s.fraction / tier
        equity = max(
            basis / limits.basis_cap,
            basis / limits.share if basis > limits.anchor else Decimal(0),
        )
        point = equity.quantize(Decimal(".01"), rounding=ROUND_CEILING)
        if not s.equity < point <= 100_000_000:
            return None
        above = _at(s, limits, point)
        below = _at(s, limits, point - Decimal(".01"))
        if (
            above.status == "accepted"
            and above.fit.status == "trial"
            and below.fit.status != "trial"
            and above.fit.selected.units < above.fit.normal.units
        ):
            return fmt(point)
        return None


def illustrate(s: Scenario, limits: Limits) -> dict:
    d = _at(s, limits, s.equity)
    basis = sizing_amount(s.equity, limits)
    return {
        "equity": fmt(s.equity),
        "basis": fmt(basis),
        "unrounded_notional": fmt(basis * s.fraction),
        "decision": d.model_dump(mode="json"),
        "id": d.key,
        "trial_equity": funding_point(s, limits, d),
        "basis_after_ten": fmt(sizing_amount(s.equity + 10, limits)),
        "exception_possible": d.reasons == ("normal_only",),
    }


@lru_cache(maxsize=32)
def _competition(s: Scenario, limits: Limits) -> str:
    """Cache only public, synthetic outcomes. Never reuse a decision or an approval."""
    rows = []
    for graduated in (False, True):
        for one_coin in (False, True):
            b, settings = competition(
                s.equity,
                s.fraction,
                s.side,
                limits,
                graduated=graduated,
                one_coin=one_coin,
            )
            decisions = admit(b, settings)
            accepted = [d for d in decisions if d.status == "accepted"]
            last = accepted[-1].after if accepted else decisions[0].before
            rejected = next((d for d in decisions if d.status != "accepted"), None)
            stress = next(item for item in last.checks if item.name == "pool_stress")
            rows.append(
                {
                    "stage": "normal" if graduated else "trial",
                    "markets": len(b.snapshot.markets),
                    "signals": len(decisions),
                    "admitted": len(accepted),
                    "spent": fmt(stress.used),
                    "cap": fmt(stress.limit),
                    "tier": fmt(accepted[0].fit.selected.tier) if accepted else None,
                    "notional": fmt(accepted[0].fit.selected.notional)
                    if accepted
                    else None,
                    "first_hold": rejected.reasons[0]
                    if rejected and rejected.reasons
                    else None,
                }
            )
    return json.dumps(rows, sort_keys=True)


def render(
    body: PreviewRequest, active: PaperPolicy, limits: Limits, revision: int, now: int
) -> dict:
    candidate = body.policy or active
    values = body.limits or limits
    preview = illustrate(body.scenario, values)
    baseline = illustrate(body.scenario, limits) if values != limits else preview
    result = {
        "version": 1,
        "network": "simulation",
        "scope_id": body.scope_id,
        "revision": revision,
        "policy": candidate.model_dump(mode="json"),
        "limits": values.model_dump(mode="json"),
        "scenario": body.scenario.model_dump(mode="json"),
        "before": baseline,
        "after": preview,
        "competition": json.loads(_competition(body.scenario, values)),
        "activation_allowed": False,
        "effective_ms": now,
        "expires_ms": now + 120_000,
    }
    return {**result, "digest": identity(result)}
