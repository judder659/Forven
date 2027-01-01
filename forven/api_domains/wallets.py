"""Bind wallet reviews to the public routes shown in Settings."""
from __future__ import annotations

import hashlib
import json
import math
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import NamedTuple

from fastapi import HTTPException

from forven import config
from forven.control_plane.venue_settings import require_clear_route, wallet_route_lock
from forven.db import kv_get, kv_read_scope
from forven.exchange import books, hyperliquid, subaccounts
from forven.settings_apply import credential_access

_REVIEW_AGAIN = "The wallet account, network or routing could not be confirmed. Refresh Wallets and review the action again."


class _Route(NamedTuple):
    scope: str
    testnet: bool
    owner: str


def _route() -> _Route | None:
    from forven.daemon import live_network_unconfirmed

    # Use the same effective network as the signer. Direction books can be
    # funded even with split routing off, so include both addresses always.
    with credential_access(), kv_read_scope():
        settings = kv_get("forven:settings", {})
        if not isinstance(settings, dict):
            raise HTTPException(503, "Cannot read the saved wallet settings.")
        if live_network_unconfirmed(config.get_execution_mode()):
            return None
        testnet = hyperliquid.resolve_configured_testnet()
        try:
            owner = hyperliquid._configured_main_wallet()
        except FileNotFoundError as exc:
            if not str(exc).startswith("HyperLiquid credentials are not configured."):
                raise
            owner = ""
    addresses = [
        owner, settings.get("hyperliquid_wallet"), settings.get("hyperliquid_api_address"),
        books.long_book_address(settings), books.short_book_address(settings),
    ]
    identity = [
        testnet, books.books_enabled(settings),
        [str(address or "").strip().lower() for address in addresses],
        sorted((label, address.lower()) for label, address in books.named_wallets(settings).items()),
    ]
    digest = hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
    return _Route(digest, testnet, owner.strip().lower())


def _book_equities(testnet: bool) -> dict:
    """A label alone cannot tie a daemon balance to the account on screen."""
    from forven.daemon import account_scope
    from forven.portfolio.book import MAX_ACCOUNT_AGE_MS, timestamp

    state = kv_get("daemon_state", {})
    account = state.get("exchange_account") if isinstance(state, dict) else None
    if not isinstance(account, dict) or not isinstance(account.get("books"), dict):
        return {}
    synced = timestamp(account.get("synced_at"))
    if (
        account.get("network") != ("testnet" if testnet else "mainnet")
        or account.get("degraded") is not False
        or synced is None or not 0 <= time.time_ns() // 1_000_000 - synced <= MAX_ACCOUNT_AGE_MS
        or not account.get("account_scope") or account["account_scope"] != account_scope(testnet)
    ):
        return {}
    return {
        label: value for label, value in account["books"].items()
        if type(value) in (int, float) and math.isfinite(value)
    }


def wallet_snapshot(*, light: bool) -> dict:
    # A slow balance lookup must never pair the previous account's results
    # with the next account's review. Reads don't hold the action lock.
    # Reuse the request's connection without opening a transaction. The
    # second read must be able to observe a concurrent Settings commit.
    with kv_read_scope():
        route = _route()
        if route is None:
            # Keep the saved wallet list visible without reading balances or
            # issuing a review for a guessed network.
            with credential_access():
                saved = hyperliquid._load_creds_from_forven_settings()
            if any(saved.get(key) for key in ("HL_WALLET_ADDRESS", "HL_API_KEY", "HL_API_SECRET")):
                guidance = "Confirm the original wallet network in Exchange settings, then verify reconciliation."
            else:
                guidance = (
                    "Confirm the original wallet network with FORVEN_HL_USE_TESTNET in the launch environment "
                    "or USE_TESTNET in the legacy credentials file. Restart Forven and verify reconciliation."
                )
            return {
                **subaccounts.list_wallets(light=True), "can_transfer": False,
                "discovery_error": guidance,
            }
        snapshot = subaccounts.list_wallets(light=light)
        master = str((snapshot.get("master") or {}).get("address") or "").strip().lower()
        if master and master != route.owner:
            raise HTTPException(409, _REVIEW_AGAIN)
        if not light and snapshot["registered"]:
            equities = _book_equities(route.testnet)
            for wallet in snapshot["registered"]:
                wallet["equity_usd"] = equities.get(wallet["label"])
        if route != _route():
            raise HTTPException(409, _REVIEW_AGAIN)
    return {**snapshot, "wallet_scope": route.scope, "testnet": route.testnet}


@contextmanager
def reviewed_wallet_action(
    expected: str | None, *, signed: bool = False, registry_change: bool = False,
) -> Iterator[None]:
    from forven.portfolio.ownership import incumbent_hold

    with wallet_route_lock(config.FORVEN_HOME):
        if not expected or (route := _route()) is None or expected != route.scope:
            raise HTTPException(409, _REVIEW_AGAIN)
        if signed and (reason := incumbent_hold()):
            raise HTTPException(409, reason)
        if registry_change:
            # Named wallets are part of the account set verified by recovery.
            with kv_read_scope() as conn:
                require_clear_route(conn)
        try:
            yield
        except subaccounts.WalletRegistryChanged as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
