"""Diagnostic reconstruction of the retired probation minimum at its original basis.

This module never produces a quantity for execution or a candidate for allocation.
The returned dollar comparison is conditional on reaching the old sizing rule.
"""

from __future__ import annotations

from decimal import Decimal, localcontext
from typing import TYPE_CHECKING, Any

from forven.portfolio.models import Amount, Frozen, Key, Positive
from forven.portfolio.sizing import ZERO, fmt, minimum_units

if TYPE_CHECKING:
    from forven.portfolio.history import Replay


class MinimumBasis(Frozen):
    intent_id: Key
    sizing_price: Positive
    risk_cap_usd: Amount


def impact(tape: Replay) -> dict[str, Any]:
    """Compare first observations, using old economics independently of each book.

    At 4781bd38 an under-minimum request with a measured stop could be
    increased to 105% of the minimum, rounded upward to the next whole lot,
    subject to a separate per-order loss cap. Use exact lots for this audit.
    """
    with localcontext() as ctx:
        ctx.prec = 96
        seen: set[str] = set()
        missing = unchanged = refused = raised = over_full = repeated = 0
        before = after = ZERO
        examples: list[dict] = []
        for frame in tape.frames:
            inputs = {r.intent_id: r for r in frame.retired_minima}
            markets = {m.asset: m for m in frame.batch.snapshot.markets}
            for signal in frame.batch.intents:
                if signal.source != "scanner" or signal.stage != "probation":
                    continue
                key = signal.intent_id
                if key in seen:
                    repeated += 1
                    continue
                seen.add(key)
                basis = inputs.get(key)
                market = markets.get(signal.asset)
                if (
                    not basis
                    or not market
                    or not signal.legacy_units
                    or signal.stage_fraction >= 1
                    or market.revision != signal.metadata_revision
                    or frame.reconstructed
                    or frame.batch.snapshot.as_of_ms - market.at_ms
                    > frame.batch.policy.max_age_ms
                ):
                    missing += 1
                    continue
                price = basis.sizing_price
                distance = (price - signal.stop) * (1 if signal.side == "long" else -1)
                if distance <= ZERO:
                    missing += 1
                    continue
                requested = signal.legacy_units * signal.stage_fraction
                if requested * price >= market.minimum_usd:
                    unchanged += 1
                    continue
                loss = (
                    minimum_units(
                        market.minimum_usd * Decimal("1.05"), price, market.step
                    )
                    * distance
                )
                if loss > basis.risk_cap_usd:
                    refused += 1
                    continue
                original_loss = requested * distance
                above = loss > signal.legacy_units * distance
                raised += 1
                over_full += int(above)
                before += original_loss
                after += loss
                examples.append(
                    {
                        "strategy_id": signal.strategy_id,
                        "asset": signal.asset,
                        "at_ms": frame.batch.snapshot.as_of_ms,
                        "above_full": above,
                        "requested_usd": fmt(original_loss),
                        "retired_usd": fmt(loss),
                        "difference_usd": fmt(loss - original_loss),
                    }
                )
        return {
            "events": len(seen),
            "repeated": repeated,
            "missing": missing,
            "unchanged": unchanged,
            "cap_refusals": refused,
            "increased": raised,
            "above_full": over_full,
            "requested_mean_usd": fmt(before / raised) if raised else None,
            "retired_mean_usd": fmt(after / raised) if raised else None,
            "largest_increases": sorted(
                examples, key=lambda r: -Decimal(r["difference_usd"])
            )[:5],
        }
