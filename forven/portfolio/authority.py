"""Simulated confirmations. A grant has no production authority or HTTP input.

The independent confirmation/mandate owner supplies a fresh digest at each
preflight. Changing a request invalidates its approval, even at a better price.
"""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from typing import Literal

from pydantic import StrictBool

from forven.portfolio.ledger import Conflict
from forven.portfolio.models import (
    Batch,
    Frozen,
    Key,
    Millis,
    Positive,
    Scope,
    Side,
    identity,
)
from forven.portfolio.sizing import positive


class Mandate(Frozen):
    """Approved budget for one bot across its current book and proposed orders."""

    revision: Key
    strategy_id: Key
    assets: tuple[Key, ...]
    sides: tuple[Side, ...]
    max_notional_usd: Positive
    capital_usd: Positive
    max_leverage: Positive
    max_order_usd: Positive
    expires_ms: Millis


class Grant(Frozen):
    source: Literal["manual", "bot"]
    scope: Scope
    request_id: Key
    decision_id: Key
    approved_ms: Millis
    expires_ms: Millis
    confirmed: StrictBool
    mandate: Mandate | None = None

    @property
    def digest(self) -> str:
        return identity("simulation_grant", self)


def approvals(
    batch: Batch, proposals: list[dict], grants: tuple[Grant, ...], now: int
) -> dict[str, Grant]:
    """Match every proposed manual/bot order to exactly one current permission."""
    by_id = {g.decision_id: Grant.model_validate(g) for g in grants}
    if len(grants) != len(by_id):
        raise Conflict("duplicate_grant")
    approved: dict[str, Grant] = {}
    mandates: dict[str, Mandate] = {}
    gross: dict[str, Decimal] = defaultdict(Decimal)
    capital: dict[str, Decimal] = defaultdict(Decimal)
    markets = {m.asset: m for m in batch.snapshot.markets}
    intents = {i.intent_id: i for i in batch.intents}
    for d in proposals:
        if d["outcome"] != "proposed" or d["source"] == "scanner":
            continue
        signal = intents[d["intent_id"]]
        grant = by_id.pop(d["decision_id"], None)
        if (
            not grant
            or not grant.confirmed
            or grant.source != signal.source
            or grant.scope != batch.snapshot.scope
            or grant.scope.network != "simulation"
            or grant.request_id != signal.request_id
            or not batch.snapshot.as_of_ms
            <= grant.approved_ms
            <= now
            < grant.expires_ms
        ):
            raise Conflict("confirmation_unavailable")
        approved[signal.intent_id] = grant
        market = markets[signal.asset]
        units = positive(d["approved_units"])
        leverage = max(signal.leverage, market.coin_leverage)
        mandate = grant.mandate
        if signal.source == "manual":
            if (
                mandate
                or units != signal.full_units
                or positive(d["rounded_stop"]) != signal.stop
                or leverage != signal.leverage
            ):
                raise Conflict("manual_terms_changed")
            continue
        strategy_id = signal.strategy_id
        notional = units * market.upper_price
        if (
            not mandate
            or mandate.strategy_id != strategy_id
            or mandate.expires_ms <= now
            or signal.asset not in mandate.assets
            or signal.side not in mandate.sides
            or notional > mandate.max_order_usd
            or leverage > mandate.max_leverage
            or mandates.setdefault(strategy_id, mandate) != mandate
        ):
            raise Conflict("mandate_invalid")
        gross[strategy_id] += notional
        capital[strategy_id] += positive(d["margin_usd"])
    if by_id:
        raise Conflict("unmatched_grant")
    # Apply a single capital ceiling to all requests, including prior inventory.
    for leg in batch.snapshot.exposures:
        if leg.strategy_id in mandates:
            market = markets.get(leg.asset)
            if not market:
                raise Conflict("mandate_exposure_unknown")
            gross[leg.strategy_id] += leg.units * max(leg.entry, market.upper_price)
            capital[leg.strategy_id] += leg.margin_usd
    for strategy_id, mandate in mandates.items():
        if (
            gross[strategy_id] > mandate.max_notional_usd
            or capital[strategy_id] > mandate.capital_usd
        ):
            raise Conflict("mandate_budget")
    return approved
