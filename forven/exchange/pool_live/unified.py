"""Dedicated USDC collateral. No deposits, borrowing, cross-DEX netting or mode changes."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from forven.exchange.pool_live.transport import (
    Json,
    Target,
    identifier,
    integer,
    number,
    obj,
    rows,
)
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import Frozen, Key, Millis, Positive, Amount, identity
from forven.portfolio.pool_models import Collateral
from forven.portfolio.sizing import ZERO

MICRO = Decimal("0.000001")


class Balance(Frozen):
    total: Positive
    hold: Amount
    after_maintenance: Amount


def balance(raw: Any) -> Balance:
    """Require a single native USDC balance, never add the perps account value."""
    block = obj(raw)
    balances = rows(block.get("balances"))
    free = rows(block.get("tokenToAvailableAfterMaintenance"))
    if len(balances) != 1 or len(free) != 1:
        raise Conflict("unified_collateral_scope")
    line, amount = obj(balances[0]), rows(free[0])
    if (
        line.get("coin") != "USDC"
        or integer(line.get("token")) != 0
        or len(amount) != 2
        or integer(amount[0]) != 0
        or any(k in line for k in ("borrow", "debt", "borrowed", "liability"))
    ):
        raise Conflict("unified_token_mismatch")
    total = number(line.get("total"), positive=True)
    hold = number(line.get("hold"), unsigned=True)
    remaining = number(amount[1], unsigned=True)
    if max(hold, remaining) > total:
        raise Conflict("unified_balance_inconsistent")
    return Balance(total=total, hold=hold, after_maintenance=remaining)


def other_dexes(raw: Any) -> tuple[str, ...]:
    """Hyperliquid names the native DEX with the first null entry."""
    roster = rows(raw)
    if not roster or roster[0] is not None or len(roster) < 2:
        raise Conflict("dex_inventory_missing")
    names = [identifier(obj(row).get("name")) for row in roster[1:]]
    if len(set(names)) != len(names):
        raise Conflict("duplicate_dex")
    return tuple(sorted(names))


def check_dexes(
    target: Target,
    states: Any,
    orders: dict[str, Json],
    native: Json,
    now: int,
    age: int,
) -> None:
    """Reject foreign orders and positions, even if their USDC hold happens to be zero."""
    expected = set(target.other_dexes)
    if target.account_mode != "unified" or not expected or set(orders) != expected:
        raise Conflict("dex_inventory_missing")
    for dex, request in orders.items():
        if (
            request.get("dex") != dex
            or str(request.get("user")).lower() != target.owner
            or rows(request.get("orders"))
        ):
            raise Conflict("foreign_venue_order")
    users = obj(states)
    if str(users.get("user")).lower() != target.owner:
        raise Conflict("foreign_account")
    seen: set[str] = set()
    for pair in rows(users.get("clearinghouseStates")):
        if len(rows(pair)) != 2 or not isinstance(pair[0], str) or pair[0] in seen:
            raise Conflict("duplicate_dex")
        dex, value = pair[0], obj(pair[1])
        seen.add(dex)
        if not 0 <= now - integer(value.get("time")) <= age:
            raise Conflict("stale_dex_inventory")
        if dex == "":
            if {k: v for k, v in value.items() if k != "time"} != {
                k: v for k, v in native.items() if k != "time"
            }:
                raise Conflict("torn_account_cut")
            continue
        if (
            dex not in expected
            or rows(value.get("assetPositions"))
            or number(value.get("crossMaintenanceMarginUsed"), unsigned=True)
            or any(
                number(obj(value.get(kind)).get(key), unsigned=True)
                for kind in ("marginSummary", "crossMarginSummary")
                for key in ("totalNtlPos", "totalMarginUsed")
            )
        ):
            raise Conflict("foreign_venue_exposure")
    if seen != expected | {""}:
        raise Conflict("dex_inventory_missing")


class Scope(Frozen):
    """Verified foreign inventory and paired spot/derivative reads for one account cut."""

    owner: Key
    native: Key
    at_ms: Millis
    funds: Balance
    roster: Key


def verify(
    target: Target,
    before: Any,
    after: Any,
    native: Json,
    states: Json,
    orders: dict[str, Json],
    now: int,
    age: int,
) -> Scope:
    check_dexes(target, states, orders, native, now, age)
    funds = balance(before)
    if funds != balance(after):
        raise Conflict("torn_collateral_cut")
    return Scope(
        owner=target.account.key,
        native=identity(native),
        at_ms=now,
        funds=funds,
        roster=identity(target.other_dexes),
    )


def collateral(
    target: Target,
    raw: Json,
    scope: Scope,
    now: int,
    positions: dict[str, Decimal],
    charge: Decimal,
    locked: Decimal,
    isolated: Decimal,
    maximum_cross_maintenance: Decimal,
) -> Collateral:
    if (
        target.account_mode != "unified"
        or scope.owner != target.account.key
        or scope.native != identity(raw)
        or scope.at_ms != now
        or scope.roster != identity(target.other_dexes)
    ):
        raise Conflict("unified_scope_changed")
    funds = scope.funds
    maintenance = number(raw.get("crossMaintenanceMarginUsed"), unsigned=True)
    # The spot total is the shared equity. Isolated initial margin plus unrealized
    # P&L stays with the isolated position. Order holds can overlap used margin.
    if (
        min(charge, locked, isolated) < ZERO
        or isolated > locked
        or max(charge, locked) > funds.total
        or funds.hold > locked + MICRO
        or maintenance > maximum_cross_maintenance + MICRO
        or maximum_cross_maintenance > ZERO
        and maintenance <= ZERO
        or maintenance
        and maintenance >= funds.total - isolated
        or not any(positions.values())
        and (funds.hold or funds.total != funds.after_maintenance or maintenance)
    ):
        raise Conflict("unified_margin_not_reconciled")
    # Never lend out an unrealized surplus from an isolated position. Add back
    # only the normalized charge expected by the portfolio capacity verifier.
    available = min(
        funds.after_maintenance, funds.total - max(locked, charge, funds.hold)
    )
    return Collateral(
        account=target.account.key,
        at_ms=now,
        equity=funds.total,
        available=available,
        charged=charge,
        net_of_charge=True,
        complete=True,
        positions_id=identity(positions),
        liquidation_verified=True,
    )
