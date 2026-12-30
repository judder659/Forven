"""On-demand leverage and margin reconciliation. No exchange writes or credentials."""

from __future__ import annotations

import re
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from typing import Any

import httpx

from forven.exchange.pool_live import transport as wire
from forven.portfolio import pool_account as account, read_model
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import identity
from forven.portfolio.pool_models import Limits
from forven.portfolio.sizing import fmt, positive
from forven.strategies.execution_contract import execution_binding

_WINDOW_MS = 120_000
_GUARD = threading.Lock()
_cached: tuple[str, int, dict[str, Any]] | None = None
Targets = dict[str, tuple[str, ...] | None]


def targets(conn: sqlite3.Connection) -> Targets:
    expected: dict[str, set[Decimal]] = {}
    missing = set()
    query = "SELECT * FROM strategies WHERE stage IN ('live','live_graduated','deployed') ORDER BY id"
    for s in conn.execute(query):
        asset = str(s["symbol"]).upper().split("/")[0]
        if not re.fullmatch("[A-Z0-9]{1,16}", asset):
            raise Conflict("market_unavailable")
        expected.setdefault(asset, set())
        try:
            binding, error = execution_binding(dict(s), read_conn=conn)
            if error or binding.get("asset") != asset or binding.get("paper_only"):
                missing.add(asset)
            else:
                expected[asset].add(positive(binding.get("leverage")))
        except (ValueError, TypeError, KeyError, AttributeError):
            missing.add(asset)
    return {
        k: None if k in missing else tuple(fmt(v) for v in sorted(x))
        for k, x in sorted(expected.items())
    }


def _details(
    client: httpx.Client,
    wallet: account.Wallet,
    asset: str,
    requested: tuple[str, ...] | None,
) -> dict[str, Any]:
    info: dict[str, Any] = {
        "asset": asset,
        "tested": requested,
        "mode": None,
        "leverage": None,
    }
    try:
        url = "https://" + wire.HOSTS[wallet.network] + "/info"
        with client.stream(
            "POST",
            url,
            json={"type": "activeAssetData", "user": wallet.address, "coin": asset},
        ) as reply:
            row = wire.obj(wire.response(reply, account.BUDGET))
        setting = wire.obj(row.get("leverage"))
        if (
            row.get("coin") != asset
            or str(row.get("user")).lower() != wallet.address
            or setting.get("type") not in ("cross", "isolated")
        ):
            raise Conflict("market_unavailable")
        leverage = wire.integer(setting.get("value"), minimum=1)
        cap = Limits(revision="market-inspection").leverage
        reasons = []
        if setting["type"] != "cross":
            reasons.append(
                "isolated_proof_required"
                if leverage == 1
                else "unsupported_isolated_leverage"
            )
        if leverage > cap:
            reasons.append("above_limit")
        if not requested:
            reasons.append("missing_binding")
        elif requested != (str(leverage),):
            reasons.append("leverage_review")
        info.update(mode=setting["type"], leverage=leverage, issues=reasons)
    except (ValueError, TypeError, httpx.HTTPError, OSError, KeyError):
        info["issues"] = ["unverified"]
    return info


def inspect(wallet: account.Wallet, requested: Targets) -> dict[str, Any]:
    if (
        len(requested) > 20
        or wallet.network not in wire.HOSTS
        or any(not re.fullmatch("[A-Z0-9]{1,16}", symbol) for symbol in requested)
    ):
        raise Conflict("market_scope_unsupported")
    started = wire.utc_ms()
    rows = []
    if requested:
        weight = wire.WEIGHTS["activeAssetData"] * len(requested)
        # Reserve two complete dashboard refreshes plus recovery room. Charge
        # the full batch before starting so retries cannot multiply venue load.
        if account.BUDGET.room() < 375 + weight + 180:
            raise Conflict("market_read_cooling_down")
        account.BUDGET.take(weight)
        with wire.tls_client() as client, ThreadPoolExecutor(max_workers=4) as pool:
            pending = [
                pool.submit(_details, client, wallet, k, v)
                for k, v in requested.items()
            ]
            rows = [job.result() for job in pending]
    if not 0 <= wire.utc_ms() - started < account.MAX_AGE:
        raise Conflict("market_read_expired")
    return {
        "version": 1,
        "network": wallet.network,
        "account_tag": wallet.tag,
        "observed_ms": started,
        "activation_allowed": False,
        "rows": rows,
    }


def snapshot() -> dict[str, Any]:
    global _cached
    with _GUARD:
        wallet = account._wallet()
        with read_model.read() as conn:
            expected = targets(conn)
        key = identity(wallet.tag, expected)
        now = wire.utc_ms()
        if _cached and _cached[0] == key and 0 <= now - _cached[1] < _WINDOW_MS:
            data = _cached[2]
        else:
            data = inspect(wallet, expected)
            with read_model.read() as conn:
                if expected != targets(conn):
                    raise Conflict("market_roster_changed")
            _cached = key, data["observed_ms"], data
        if wallet != account._wallet():
            raise Conflict("wallet_changed")
        age = wire.utc_ms() - data["observed_ms"]
        if not 0 <= age < _WINDOW_MS:
            raise Conflict("market_read_expired")
        return dict(data, valid_ms=_WINDOW_MS - age)
