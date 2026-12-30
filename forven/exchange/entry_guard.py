"""Last-mile IOC checks. A price bound can only veto an already authorized entry.

A netting reduction may cross zero. Such an order is issued exclusively by the
existing, locked netting owner, never inferred from an order ID or its direction.
"""

from __future__ import annotations

import math
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal

from forven.portfolio.models import identity
from forven.portfolio.sizing import fmt, positive


def require_incumbent_signer() -> None:
    """A deployment-mode veto for every legacy SDK mutation, including maintenance.

    Compare mode is observational. Selecting the pool cannot grant the legacy
    path a second lease. A real pool signer is not provisioned by this build.
    """
    from forven.portfolio.ownership import incumbent_hold

    reason = incumbent_hold()
    if reason:
        raise RuntimeError(reason)


@dataclass(frozen=True)
class EntryBound:
    trade_id: str
    strategy_id: str
    asset: str
    buy: bool
    units: Decimal
    reference: Decimal
    worst_price: Decimal
    upper_price: Decimal
    stop: Decimal
    decimals: int | None
    testnet: bool
    expires_at: float
    netted: bool
    # Ephemeral. Never write account addresses to receipts.
    account_tag: str
    request_key: str
    attempt: str
    take_profit: Decimal | None = None
    exact_size: bool = False
    pool_revision: str | None = None

    @property
    def terms(self) -> str:
        """Bind a single leverage acknowledgement to these exact order terms."""
        return identity(
            self.trade_id,
            self.strategy_id,
            self.asset,
            self.buy,
            fmt(self.units),
            fmt(self.reference),
            fmt(self.worst_price),
            fmt(self.upper_price),
            fmt(self.stop),
            self.decimals,
            self.testnet,
            self.netted,
            self.account_tag,
            self.exact_size,
            self.request_key,
            self.attempt,
            self.expires_at,
            fmt(self.take_profit) if self.take_profit is not None else None,
            self.pool_revision,
        )

    @property
    def adverse_risk(self) -> Decimal:
        return self.units * abs(self.worst_price - self.stop)

    @property
    def valuation(self) -> Decimal:
        return self.units * self.upper_price

    def validate(
        self,
        *,
        order: dict,
        mid: float,
        stop: float | None,
        testnet: bool,
        decimals: int | None,
        now: float,
        account_tag: str,
        take_profit: float | None = None,
    ) -> None:
        if not math.isfinite(self.expires_at) or now >= self.expires_at:
            raise ValueError("decision_expired")
        if (
            self.testnet is not testnet
            or not self.account_tag
            or self.account_tag != account_tag
        ):
            raise ValueError("account_changed")
        if self.decimals is None or decimals != self.decimals:
            raise ValueError("precision_unknown")
        if (
            order.get("is_buy") is not self.buy
            or order.get("coin") != self.asset
            or order.get("reduce_only") is not False
            or order.get("order_type") != {"limit": {"tif": "Ioc"}}
        ):
            raise ValueError("intent_changed")
        units, price, mark = (
            positive(order.get("sz")),
            positive(order.get("limit_px")),
            positive(mid),
        )
        if units > self.units or (self.exact_size and units != self.units):
            raise ValueError("size_changed")
        if units % Decimal(1).scaleb(-decimals):
            raise ValueError("invalid_lot")
        if (self.buy and price > self.worst_price) or (
            not self.buy and price < self.worst_price
        ):
            raise ValueError("price_bound_exceeded")
        if max(mark, price) > self.upper_price:
            raise ValueError("valuation_bound_exceeded")
        if units * price < 10:
            raise ValueError("below_minimum")
        if (self.buy and mark <= self.stop) or (not self.buy and mark >= self.stop):
            raise ValueError("stop_crossed")
        if (self.netted and stop is not None) or (
            not self.netted and positive(stop) != self.stop
        ):
            raise ValueError("stop_changed")
        target = positive(take_profit) if take_profit is not None else None
        if target != (None if self.netted else self.take_profit):
            raise ValueError("target_changed")
        if self.take_profit is not None and (
            (self.buy and mark >= self.take_profit)
            or (not self.buy and mark <= self.take_profit)
        ):
            raise ValueError("target_crossed")


def account_tag(address: str | None) -> str:
    import hashlib

    normalized = str(address or "").strip().lower()
    return hashlib.sha256(normalized.encode()).hexdigest() if normalized else ""


@dataclass(frozen=True)
class NettingAdjustment:
    """Exact non-entry order issued by the netting owner's locked maintenance paths."""

    asset: str
    side: str
    units: float
    testnet: bool
    purpose: str

    request_id: str
    wallet_tag: str

    def matches(
        self,
        asset: str,
        side: str,
        size: float,
        testnet: bool,
        request_id: str | None,
        wallet: str,
    ) -> bool:
        return (
            _active_adjustment.get() is self
            and self.purpose in {"close", "carry", "operator_repair"}
            and self.request_id
            and self.request_id == request_id
            and self.wallet_tag == account_tag(wallet)
            and bool(self.wallet_tag)
            and (self.asset, self.side, self.units, self.testnet)
            == (asset, side, size, testnet)
        )


_active_adjustment: ContextVar[NettingAdjustment | None] = ContextVar(
    "netting_adjustment", default=None
)


@contextmanager
def maintenance_scope(order: NettingAdjustment) -> Iterator[None]:
    """Allow only this exact maintenance request for the duration of the owner's call."""
    token = _active_adjustment.set(order)
    try:
        yield
    finally:
        _active_adjustment.reset(token)
