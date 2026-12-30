"""Public account observations for the disarmed, local shared-capital desk.

This is deliberately separate from a signed engine report. No observation here
can create a mandate, identify a strategy owner, place orders or authorize risk.
"""

from __future__ import annotations

import sqlite3
import threading
from typing import Any

import httpx

from forven.db import get_db_best_effort
from forven.exchange.pool_live import account_info, transport as wire
from forven.exchange.pool_live.account_info import (
    BUDGET as BUDGET, WEIGHTS as WEIGHTS, Wallet as Wallet, local_network as local_network,
    _checked_state, _orders, _read, _symbol,
)
from forven.portfolio import read_model
from forven.portfolio.ledger import Conflict
from forven.portfolio.sizing import fmt

MAX_AGE = 30_000
_LOCK = threading.Lock()
_recent: tuple[str, int, dict[str, Any]] | None = None


def _wallet() -> Wallet:
    return account_info.wallet(get_db_best_effort)


def _side(row: dict[str, Any]) -> str:
    if row.get("side") not in ("A", "B"):
        raise Conflict("invalid_side")
    return "buy" if row["side"] == "B" else "sell"


def _price(row: dict[str, Any], key: str) -> str:
    return fmt(wire.number(row.get(key), positive=True))


def _positions(state: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for item in state["assetPositions"]:
        p = wire.obj(wire.obj(item).get("position"))
        quantity = wire.number(p.get("szi"))
        if not quantity:
            raise Conflict("invalid_position_size")
        out.append(
            dict(
                asset=_symbol(p.get("coin")),
                side="long" if quantity > 0 else "short",
                units=fmt(abs(quantity)),
                entry=_price(p, "entryPx"),
                value=fmt(wire.number(p.get("positionValue"), unsigned=True)),
                unrealized=fmt(wire.number(p.get("unrealizedPnl"))),
            )
        )
    return out


def _order(o: dict[str, Any]) -> dict[str, Any]:
    if type(o.get("reduceOnly")) is not bool:
        raise Conflict("invalid_order")
    return dict(
        asset=_symbol(o.get("coin")),
        side=_side(o),
        units=_price(o, "sz"),
        limit=_price(o, "limitPx"),
        reduce_only=o["reduceOnly"],
        trigger=_price(o, "triggerPx") if o.get("isTrigger") is True else None,
    )


def _cash(data: Any) -> dict[str, str]:
    balances = wire.rows(wire.obj(data).get("balances"))
    usd = [r for r in balances if wire.obj(r).get("coin") == "USDC"]
    if len(usd) != 1:
        raise Conflict("usdc_balance_unavailable")
    return {
        k: fmt(wire.number(usd[0].get(k), unsigned=True)) for k in ("total", "hold")
    }


def _fill(f: dict[str, Any]) -> dict[str, Any]:
    labels = (
        "Open Long",
        "Open Short",
        "Close Long",
        "Close Short",
        "Long > Short",
        "Short > Long",
        "Buy",
        "Sell",
    )
    return dict(
        at_ms=wire.integer(f.get("time"), minimum=1),
        asset=_symbol(f.get("coin")),
        direction=f.get("dir") if f.get("dir") in labels else _side(f).title(),
        price=_price(f, "px"),
        units=_price(f, "sz"),
        fee=fmt(wire.number(f.get("fee"))),
        token=_symbol(f.get("feeToken")),
        realized=fmt(wire.number(f.get("closedPnl"))),
    )


def _screen_equity(mode: str, state: Any, spot: Any) -> str | None:
    """Illustrative, flat-account basis only. This never provides live collateral."""
    if mode == "standard":
        s = wire.obj(state)
        total = wire.number(s["marginSummary"].get("accountValue"), positive=True)
        if total != wire.number(s.get("withdrawable"), positive=True):
            return None
        return fmt(total)
    if mode != "unified":
        return None
    spot = wire.obj(spot)
    balances = wire.rows(spot.get("balances"))
    available = wire.rows(spot.get("tokenToAvailableAfterMaintenance"))
    # Avoid adding the perps view of the very same collateral. Restrict this
    # illustration to a single idle USDC balance with complete token evidence.
    if len(balances) != 1 or len(available) != 1:
        return None
    row = wire.obj(balances[0])
    quote = wire.rows(available[0])
    if (row.get("coin") != "USDC" or wire.integer(row.get("token")) != 0
            or wire.number(row.get("hold"), unsigned=True) != 0
            or len(quote) != 2 or wire.integer(quote[0]) != 0):
        return None
    total = wire.number(row.get("total"), positive=True)
    return fmt(total) if wire.number(quote[1], positive=True) == total else None


def observe(wallet: Wallet, at: int) -> dict[str, Any]:
    # Missing fields stay unknown independently. A partial read is useful to
    # an operator, never to the handoff or an entry check.
    data: dict[str, Any] = dict(
        source="hyperliquid",
        network=wallet.network,
        account_tag=wallet.tag,
        observed_ms=at,
        cash=None,
        margin=None,
        positions=None,
        orders=None,
        fills=None,
        account_mode="unknown",
        screen_equity=None,
    )
    state = spot = None
    with wire.tls_client() as client:
        try:
            state = _checked_state(_read(client, wallet, "clearinghouseState"))
            data["positions"] = _positions(state)
            data["margin"] = fmt(
                wire.number(state["marginSummary"]["totalMarginUsed"], unsigned=True)
            )
        except (ValueError, httpx.HTTPError, OSError):
            pass
        try:
            data["orders"] = [_order(o) for o in _orders(client, wallet)]
        except (ValueError, httpx.HTTPError, OSError):
            pass
        try:
            spot = _read(client, wallet, "spotClearinghouseState")
            data["cash"] = _cash(spot)
        except (ValueError, httpx.HTTPError, OSError):
            pass
        try:
            mode = _read(client, wallet, "userAbstraction")
            if isinstance(mode, str):
                data["account_mode"] = {
                    "disabled": "standard", "unifiedAccount": "unified",
                    "portfolioMargin": "portfolio_margin", "dexAbstraction": "dex_abstraction",
                }.get(mode, "unknown")
            if data["positions"] == [] and data["orders"] == [] and data["margin"] == "0":
                data["screen_equity"] = _screen_equity(data["account_mode"], state, spot)
        except (ValueError, KeyError, TypeError, httpx.HTTPError, OSError):
            pass
        try:
            fills = wire.rows(_read(client, wallet, "userFillsByTime"))
            if len(fills) < 2000:
                ordered = sorted(
                    fills,
                    key=lambda f: wire.integer(wire.obj(f).get("time")),
                    reverse=True,
                )
                data["fills"] = [_fill(f) for f in ordered[:12]]
        except (ValueError, httpx.HTTPError, OSError):
            pass
    return data


def _projection(wallet: Wallet, at: int) -> dict[str, Any]:
    from forven.portfolio.pool_upgrade import assessment

    data = observe(wallet, at)
    try:
        with read_model.read() as conn:
            data["upgrade"] = assessment(conn, wallet.network, wallet.address, at, data)
    except (ArithmeticError, AttributeError, TypeError, KeyError, OSError, sqlite3.Error, ValueError):
        # Preserve independently verified exchange fields if history is unavailable.
        data["upgrade"] = None
    data.pop("screen_equity", None)
    return data


def snapshot() -> dict[str, Any]:
    """Bound polling and expire from the start of the read, including transit."""
    global _recent
    with _LOCK:
        wallet = _wallet()
        now = wire.utc_ms()
        if _recent and _recent[0] == wallet.tag and 0 <= now - _recent[1] < 10_000:
            data = _recent[2]
        else:
            data = _projection(wallet, now)
            if _wallet() != wallet:
                raise Conflict("wallet_changed")
            _recent = wallet.tag, now, data
        now = wire.utc_ms()
        age = now - data["observed_ms"]
        if not 0 <= age < MAX_AGE:
            raise Conflict("account_read_expired")
        return dict(
            data, as_of_ms=now, valid_ms=MAX_AGE - age, activation_allowed=False
        )
