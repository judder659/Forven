"""Read-only Hyperliquid account information during a paused handoff.

The caller supplies the database reader. Neither dashboard history nor a
cached account view may participate in an empty-book reconciliation.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
import os
import re
import sqlite3
from typing import Any

import httpx

from forven.exchange.pool_live import transport as wire
from forven.portfolio import book, ownership
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import identity

Reader = Callable[[float], AbstractContextManager[sqlite3.Connection]]

WEIGHTS = {
    "clearinghouseState": 2,
    "userAbstraction": 20,
    "frontendOpenOrders": 20,
    "openOrders": 20,
    "spotClearinghouseState": 2,
    "userFillsByTime": 20,
}
BUDGET = wire.Budget()


def local_network() -> str | None:
    """Opt-in, fixed network. Never fall back from an enrolled or broken signer."""
    network = os.getenv("FORVEN_POOL_NETWORK")
    if (
        os.getenv("FORVEN_POOL_ACCOUNT_VIEW") != "1"
        or os.getenv("FORVEN_ALLOW_MAINNET") != "0"
        or network not in wire.HOSTS
        or os.getenv("FORVEN_ALLOCATION_MODE") != "pool"
        or any(
            os.getenv("FORVEN_POOL_" + k)
            for k in ("TRUST_ID", "PACKET_ID", "STATUS_DIR")
        )
    ):
        return None
    return network


@dataclass(frozen=True, repr=False)
class Wallet:
    network: str
    address: str

    @property
    def tag(self) -> str:
        return identity("pool-account-view", self.network, self.address)[:12]


def wallet(connect: Reader, *, idle: bool = False) -> Wallet:
    from forven.sim.clock import is_sim_active

    network = local_network()
    if network is None or ownership.configured() != "pool" or is_sim_active():
        raise Conflict("account_view_disabled")
    with connect(0.25) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        settings = book.kv(conn, "forven:settings")
        address = str(settings.get("hyperliquid_wallet") or "").lower().strip()
        if (
            not re.fullmatch("0x[0-9a-f]{40}", address)
            or not int(address, 16)
            or address
            == str(settings.get("hyperliquid_api_address") or "").lower().strip()
            or settings.get("hyperliquid_testnet") is not (network == "testnet")
            or settings.get("live_books_enabled", False) is not False
            or settings.get("hyperliquid_named_wallets", {}) != {}
            or conn.execute("SELECT 1 FROM pool_owners LIMIT 1").fetchone()
        ):
            raise Conflict("account_scope_unverified")
        if idle:
            # Never pass an empty read to the legacy recovery code when it
            # could ghost-close a trade, clear a pending claim or repair a stop.
            if conn.execute("""
                SELECT 1 FROM trades
                WHERE lower(trim(coalesce(execution_type,'live'))) NOT IN
                      ('paper','paper_challenger','simulation','replay')
                AND upper(coalesce(status,'')) NOT IN
                      ('CLOSED','CANCELLED','CANCELED','REJECTED','FAILED')
                UNION ALL SELECT 1 FROM portfolio_positions WHERE execution_type='live'
                UNION ALL SELECT 1 FROM pool_legs WHERE closed_ms IS NULL
                UNION ALL SELECT 1 FROM pool_orders WHERE terminal_ms IS NULL
                LIMIT 1""").fetchone():
                raise Conflict("open_local_claim")
            for name in (
                "live_netting_stops",
                "live_netting_carry",
                "live_netting_carry_pending",
                "live_netting_mismatch",
            ):
                if conn.execute(
                    "SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (name,)
                ).fetchone():
                    if conn.execute(f"SELECT 1 FROM {name} LIMIT 1").fetchone():
                        raise Conflict("open_local_claim")
    return Wallet(network, address)


def _read(client: httpx.Client, wallet: Wallet, kind: str) -> Any:
    BUDGET.take(WEIGHTS[kind])
    request: dict[str, Any] = {"type": kind, "user": wallet.address}
    if kind == "userFillsByTime":
        request["startTime"] = wire.utc_ms() - 86_400_000
    url = "https://" + wire.HOSTS[wallet.network] + "/info"
    with client.stream("POST", url, json=request) as reply:
        data = wire.response(reply, BUDGET)
    if kind == "userFillsByTime" and wire.rows(data):
        BUDGET.take((len(data) + 19) // 20, incurred=True)
    return data


def _checked_state(data: Any) -> dict[str, Any]:
    state = wire.obj(data)
    now = wire.utc_ms()
    if (
        state.get("error")
        or state.get("degraded")
        or state.get("status") in ("err", "error", "failed")
        or not -1_000 <= now - wire.integer(state.get("time")) <= 10_000
    ):
        raise Conflict("stale_positions")
    wire.rows(state.get("assetPositions"))
    summary = wire.obj(state.get("marginSummary"))
    wire.number(summary.get("totalMarginUsed"), unsigned=True)
    wire.number(summary.get("totalNtlPos"), unsigned=True)
    if not state["assetPositions"] and wire.number(summary["totalNtlPos"]) != 0:
        raise Conflict("incomplete_positions")
    return state


def _orders(client: httpx.Client, wallet: Wallet) -> list[dict[str, Any]]:
    """An absent or inconsistent list is never a verified zero."""
    rich = wire.rows(_read(client, wallet, "frontendOpenOrders"))
    compact = wire.rows(_read(client, wallet, "openOrders"))

    def ids(items: list[Any]) -> set[tuple[int, str]]:
        values = {
            (wire.integer(wire.obj(o).get("oid"), minimum=1), _symbol(o.get("coin")))
            for o in items
        }
        if len(values) != len(items):
            raise Conflict("duplicate_order")
        return values

    if ids(rich) != ids(compact):
        raise Conflict("orders_changed")
    return rich


def idle_inventory(
    testnet: bool, account_address: str | None, *, orders: bool, connect: Reader
) -> Any:
    """Keep normal reconciliation running only for an idle, single-wallet handoff.

    Always fetch again. A cached dashboard projection must never clear a hold.
    A nonempty observation is visible on the desk but never handed to the
    incumbent for adoption or protective-order management.
    """
    try:
        w = wallet(connect, idle=True)
        if account_address is not None or testnet is not (w.network == "testnet"):
            raise Conflict("wallet_changed")
        with wire.tls_client() as client:
            if orders:
                result = _orders(client, w)
                occupied = bool(result)
            else:
                result = _checked_state(_read(client, w, "clearinghouseState"))
                occupied = bool(result["assetPositions"])
        if occupied or wallet(connect, idle=True) != w:
            raise Conflict("handoff_changed")
        return result
    except Exception:
        raise RuntimeError(
            "Could not confirm an idle shared-capital account. Review Live trades."
        ) from None


def _symbol(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(
        r"[A-Za-z0-9_.:@/-]{1,32}", value
    ):
        raise Conflict("invalid_instrument")
    return value
