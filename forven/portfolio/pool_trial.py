"""A proposed trial change is an input to the signed scope, never a grant."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Literal

from pydantic import StrictBool, model_validator

from forven.portfolio.models import Fraction, Frozen, Key, Positive
from forven.portfolio.sizing import positive

LADDER = (Decimal(".25"), Decimal(".50"), Decimal(".75"))


class TrialReview(Frozen):
    """The proposal's operator, reviewer, window and study cover these exact terms."""

    action: Literal["smallest_valid_trial_v1"]
    account: Key
    strategy: Key
    asset: Key
    source: Key
    result: Key
    gate_revision: Key
    previous: Fraction
    tiers: tuple[Fraction, ...]
    ceiling_usd: Positive | None
    # A separate proposed authority for subsequent independent signals.
    verified_graduation: StrictBool = False

    @model_validator(mode="after")
    def ordered(self) -> TrialReview:
        if (
            self.previous not in LADDER
            or len(self.tiers) < 2
            or self.tiers
            != tuple(t for t in LADDER if self.previous <= t <= self.tiers[-1])
            or self.tiers[0] != self.previous
            or not self.gate_revision.startswith("prior-v1.")
        ):
            raise ValueError("invalid_trial_amendment")
        return self

    def matches(self, candidate: Any) -> bool:
        t, a = candidate.tracking, candidate.access
        return (
            (self.strategy, self.asset, self.source, self.result)
            == (t.strategy, t.asset, t.source, t.result)
            and self.account == a.scope
            and self.gate_revision == a.gate_revision
            and self.tiers == a.authorized_tiers == candidate.terms.tiers
            and (
                self.ceiling_usd is None
                or candidate.template.strategy_cap_usd <= self.ceiling_usd
            )
        )


def proposed(
    item: dict[str, Any],
    account: str,
    maximum: Decimal = LADDER[-1],
    *,
    verified_graduation: bool = False,
) -> TrialReview | None:
    """Project an exact old receipt. No preview, lock, demotion or other account."""
    tier = positive(item["tier_pct"]) / 100
    if (
        not item.get("gate_revision")
        or item.get("increase_reviewable") is not True
        or maximum not in LADDER
        or tier not in LADDER
        or tier >= maximum
    ):
        return None
    return TrialReview(
        action="smallest_valid_trial_v1",
        account=account,
        strategy=item["strategy"],
        asset=item["asset"],
        source=item["source"],
        result=item["result"],
        gate_revision=item["gate_revision"],
        previous=tier,
        tiers=tuple(t for t in LADDER if tier <= t <= maximum),
        ceiling_usd=item["cap_usd"],
        verified_graduation=verified_graduation,
    )


def respects_trial(candidate: Any, tier: Decimal, *, allowed: bool) -> bool:
    """Every continuation starts at the old fraction and carries no full-size grant."""
    a = candidate.access
    if a.migrated_normal or tier not in LADDER:
        return False
    amendment = getattr(candidate, "trial_review", None)
    if amendment is None:
        return (
            not a.normal_allowed
            and not a.graduation_allowed
            and a.authorized_tiers == candidate.terms.tiers == (tier,)
        )
    return (
        allowed
        and isinstance(amendment, TrialReview)
        and amendment.verified_graduation is a.graduation_allowed is a.normal_allowed
        and amendment.previous == tier
        and amendment.matches(candidate)
        and amendment.ordered() is amendment
    )
