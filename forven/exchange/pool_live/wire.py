"""The complete allowed L1 action vocabulary. Keep protocol insertion order per the SDK."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from forven.exchange.pool_live.authority import Mandate
from forven.exchange.pool_live.facts import AccountView, Expected, integer
from forven.exchange.pool_live.transport import Json, obj, rows
from forven.portfolio import pool_maintenance as maintenance
from forven.portfolio import pool_orders as orders
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import identity
from forven.portfolio.pool_risk import price_grid
from forven.portfolio.sizing import ONE, ZERO, fmt


def order_wire(view: AccountView, e: Expected) -> Json:
    r = view.instruments[e.asset]
    if (
        e.units % ONE.scaleb(-r.decimals)
        or e.limit != price_grid(e.limit, r.decimals, up=False)
        or e.trigger
        and (e.trigger != price_grid(e.trigger, r.decimals, up=False) or not e.reduce)
    ):
        raise Conflict("invalid_venue_precision")
    order_type = (
        {"trigger": {"isMarket": True, "triggerPx": fmt(e.trigger), "tpsl": "sl"}}
        if e.trigger
        else {"limit": {"tif": "Ioc"}}
    )
    return {
        "a": r.index,
        "b": e.direction == "buy",
        "p": fmt(e.limit),
        "s": fmt(e.units),
        "r": e.reduce,
        "t": order_type,
        "c": e.cloid,
    }


def requirements(
    wires: tuple[orders.Wire, ...],
) -> dict[tuple[str, str], tuple[Decimal, Decimal]]:
    demand: dict[tuple[str, str], tuple[Decimal, Decimal]] = {}
    for w in wires:
        k = (w.asset, w.side)
        units, bound = demand.get(k, (ZERO, w.limit))
        demand[k] = (units + w.units, (min if w.side == "buy" else max)(bound, w.limit))
    return demand


def iocs(
    view: AccountView, m: Mandate, wires: tuple[orders.Wire, ...]
) -> tuple[Json, tuple[Expected, ...]]:
    p = m.proposal
    if (
        not wires
        or view.account != p.account
        or len(wires) > 100
        or len({w.client_id for w in wires}) != len(wires)
    ):
        raise Conflict("invalid_order_group")
    result = []
    for w in wires:
        if (
            w.scope != p.account
            or w.signer != m.agent
            or w.epoch != p.epoch
            or w.asset not in p.routes
            or w.client_id != identity(w.scope, w.epoch, w.intent)[:32]
            or w.leverage != p.leverage.get(w.asset)
            or view.leverage.get(w.asset) != w.leverage
            or w.effect == "open"
            and (not w.stop or w.reduce_only)
            or not w.reduce_only
            and w.effect != "open"
            and (not p.allow_reopen or w.effect == "flatten")
            or w.reduce_only
            and (
                w.delta * view.positions[w.asset] >= 0
                or w.units > abs(view.positions[w.asset])
            )
        ):
            raise Conflict("unapproved_ioc")
        result.append(
            Expected(
                logical=w.client_id,
                asset=w.asset,
                direction=w.side,
                units=w.units,
                limit=w.limit,
                reduce=w.reduce_only,
            )
        )
    for (coin, side), (units, _) in requirements(wires).items():
        capacity = view.capacity[coin]
        if not all(w.reduce_only for w in wires) and units > (
            capacity.buy if side == "buy" else capacity.sell
        ):
            raise Conflict("venue_size_limit")
    return {
        "type": "order",
        "orders": [order_wire(view, e) for e in result],
        "grouping": "na",
    }, tuple(result)


def inventory(view: AccountView, m: Mandate, asset: str) -> maintenance.Inventory:
    route = next((r for r in m.routes if r.asset == asset), None)
    if not route or view.account != m.proposal.account or asset not in view.instruments:
        raise Conflict("unapproved_instrument")
    view.instruments[asset].check(route)
    return maintenance.Inventory(
        account=view.account,
        asset=asset,
        as_of_ms=view.at_ms,
        net=view.positions[asset],
        mark=view.marks[asset],
        cross=route.cross,
        leverage=view.leverage[asset],
        complete=True,
        independent=True,
        route=route,
        open_orders=tuple(sorted(k for k, v in view.working.items() if v == asset)),
        stops=tuple(s for s in view.orders.values() if s.asset == asset),
    )


def upkeep(
    view: AccountView, m: Mandate, ticket: maintenance.Ticket
) -> tuple[Json, tuple[Expected, ...]]:
    a = ticket.action
    p = m.proposal
    coin = a.asset
    state = inventory(view, m, coin)
    if (
        ticket.scope != p.account
        or ticket.epoch != p.epoch
        or ticket.release != p.key
        or state != ticket.inventory
        or p.routes.get(coin) != identity(state.route)
    ):
        raise Conflict("wrong_maintenance_authority")
    idx = view.instruments[coin].index
    if a.effect == "leverage":
        if (
            not a.leverage
            or a.leverage != p.leverage[coin]
            or state.net
            or state.stops
            or state.open_orders
            or a.leverage % 1
            or a.leverage > 3
        ):
            raise Conflict("leverage_locked")
        return {
            "type": "updateLeverage",
            "asset": idx,
            "isCross": state.cross,
            "leverage": int(a.leverage),
        }, ()
    if a.effect in ("retire", "cancel", "clear_flat"):
        if a.effect == "cancel" and a.order_id in state.open_orders:
            oid = a.order_id
        elif (
            a.effect in ("retire", "clear_flat")
            and a.order_id in view.orders
            and view.orders[a.order_id].asset == coin
            and (a.effect != "clear_flat" or not state.net)
        ):
            oid = view.order_oids[a.order_id]
        else:
            raise Conflict("order_not_cancelable")
        return {
            "type": "cancel",
            "cancels": [{"a": idx, "o": integer(int(oid), minimum=1)}],
        }, ()
    s = a.stop
    if (
        a.effect != "protect"
        or not s
        or not s.market
        or not s.resting
        or not s.reduce_only
        or not s.source == "mark"
        or s.account != view.account
        or s.asset != coin
        or s.units != abs(state.net)
        or (state.mark - s.trigger) * state.net <= 0
        or s.side != ("sell" if state.net > 0 else "buy")
    ):
        raise Conflict("invalid_disaster_stop")
    # Use an inward limit and never exceed the modeled adverse fill.
    side = ONE if s.side == "buy" else -ONE
    limit = price_grid(
        s.trigger * (ONE + side * m.limits.stop_slip),
        state.route.size_decimals,
        up=side < 0,
    )
    e = Expected(
        logical=s.order_id,
        asset=coin,
        direction=s.side,
        units=s.units,
        limit=limit,
        reduce=True,
        trigger=s.trigger,
    )
    wire = order_wire(view, e)
    if a.replace == "initial" and not state.stops:
        return {"type": "order", "orders": [wire], "grouping": "na"}, (e,)
    if a.replace == "atomic" and len(state.stops) == 1 and m.atomic_replace:
        oid = integer(int(view.order_oids[state.stops[0].order_id]), minimum=1)
        return {"type": "batchModify", "modifies": [{"oid": oid, "order": wire}]}, (e,)
    raise Conflict("unsafe_replacement")


def acknowledgements(payload: Any, count: int, kind: str) -> tuple[str | None, ...]:
    """A response ID is only a hint. Errors and missing per-item statuses remain uncertain."""
    raw = obj(payload)
    if raw.get("status") != "ok":
        raise Conflict("exchange_refusal")
    result = obj(raw.get("response"))
    if kind == "updateLeverage":
        if result.get("type") != "default":
            raise Conflict("leverage_unverified")
        return ()
    if result.get("type") != ("cancel" if kind == "cancel" else "order"):
        raise Conflict("wrong_response_type")
    entries = rows(obj(result.get("data")).get("statuses"))
    if len(entries) != max(count, 1):
        raise Conflict("ambiguous_exchange_response")
    if kind == "cancel":
        if entries != ["success"]:
            raise Conflict("cancel_unverified")
        return ()
    ids = []
    for entry in entries:
        oid = None
        if isinstance(entry, dict) and len(entry) == 1:
            for key in ("resting", "filled"):
                if key in entry:
                    oid = str(integer(obj(entry[key]).get("oid"), minimum=1))
        ids.append(oid)
    if len(set(x for x in ids if x)) != sum(x is not None for x in ids):
        raise Conflict("duplicate_venue_identity")
    return tuple(ids)
