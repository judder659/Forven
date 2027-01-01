"""Protect the account needed for reconciliation while applying Settings."""
from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from fastapi import HTTPException
from filelock import FileLock, Timeout

from forven.venue_activity import parse_testnet_choice


@contextmanager
def wallet_route_lock(home: Path, *, section: str = "", payload: dict | None = None) -> Iterator[None]:
    """Exclude route changes during a reviewed wallet action across API workers.

    Never keep a SQLite writer open over an exchange request. Unrelated risk
    edits, reconciliation, exits and the kill switch remain available.
    """
    if section and section not in ("hyperliquid", "trading-mode") and not (
        section == "risk" and isinstance(payload, dict) and any(
            key in payload for key in (
                "live_books_enabled", "live_equity_include_master",
                "hyperliquid_long_book_address", "hyperliquid_short_book_address",
            )
        )
    ):
        yield
        return
    lock = FileLock(home / ".wallet-route.lock", timeout=0, mode=0o600)
    try:
        lock.acquire()
    except Timeout as exc:
        raise HTTPException(409, "Another wallet action is in progress. Refresh and review the account when it finishes.") from exc
    except OSError as exc:
        raise HTTPException(503, "Cannot lock the wallet settings. Check the profile permissions.") from exc
    try:
        yield
    finally:
        lock.release()


def effective_mode(read_mode: Callable[[], str]) -> str:
    """Read the same configuration as the engine without rewriting its KV mirror."""
    try:
        mode = read_mode()
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        raise HTTPException(503, "Cannot verify execution mode. Check config.json and reload Settings.") from exc
    if mode not in ("paper", "live"):
        raise HTTPException(503, "Unknown execution mode. Check config.json and reload Settings.")
    return mode


def check_mode_override(requested: str, *, beta: bool) -> None:
    if requested == "paper" and not beta and os.getenv("FORVEN_EXECUTION_MODE") == "live":
        raise HTTPException(
            409, "The server forces Live using FORVEN_EXECUTION_MODE. Review open orders, then remove "
            "the override and restart in a safe maintenance window before switching to Paper.",
        )


def _address(value: object) -> str:
    return str(value or "").strip().lower()


def selected_testnet(payload: dict) -> bool | None:
    """A missing selection must not persist the display default as a routing decision."""
    selected = None
    for key in ("use_testnet", "hyperliquid_testnet"):
        if payload.get(key) is None:
            continue
        value = parse_testnet_choice(payload[key])
        if value is None:
            raise HTTPException(422, "Select Testnet or Mainnet explicitly. Nothing changed.")
        if selected is not None and selected != value:
            raise HTTPException(422, "Conflicting Hyperliquid network selections. Nothing changed.")
        selected = value
    return selected


def _unconfigured_testnet(
    state: dict, read_credentials: Callable[[], dict], legacy_path: Callable[[], str],
) -> bool:
    """Allow initial Testnet credentials under an existing unresolved hold only."""
    if (
        state.get("recovery_status") != "blocked" or state.get("recovery_network") != "testnet"
        or state.get("recovery_active") is not True or state.get("recovery_requires_operator") is not True
        or any(state.get(name) for name in (
            "account", "account_scope", "wallet", "wallet_address", "recovery_account", "recovery_account_scope",
            "recovery_open_positions", "recovery_open_orders", "recovery_position_count", "recovery_open_order_count",
        ))
    ):
        return False
    # A saved network preference can mask an older credential source. An
    # unreadable account, including a missing legacy decryption key, is unknown.
    if any(os.environ.get(name) for name in (
        "FORVEN_HL_WALLET_ADDRESS", "FORVEN_HL_API_KEY", "FORVEN_HL_API_SECRET", "FORVEN_HL_CREDS_PATH",
        "HL_WALLET_ADDRESS", "HL_API_KEY", "HL_API_SECRET",
    )):
        return False
    try:
        try:
            (Path(legacy_path()) / "settings.json").lstat()
        except FileNotFoundError:
            pass
        else:
            return False
        try:
            current = read_credentials()
        except FileNotFoundError as exc:
            return str(exc).startswith("HyperLiquid credentials are not configured.")
        return current in ({}, {"USE_TESTNET": "true"})
    except Exception:
        return False


def require_clear_route(
    conn: sqlite3.Connection, *, books_only: bool = False,
    allow_setup: Callable[[dict, bool], bool] | None = None,
) -> None:
    """Called under the same SQLite writer lock as the subsequent settings change.

    A live reservation may have neither a fill nor an order ID. An unrecognised
    execution type must not make a legacy or recovering position disappear.
    """
    from forven.venue_activity import has_unsettled_exchange_activity

    try:
        row = conn.execute("SELECT value FROM kv WHERE key = ?", ("daemon_state",)).fetchone()
        state = json.loads(row[0]) if row is not None else {}
        if not isinstance(state, dict):
            raise ValueError("Invalid daemon recovery state")
        recovering = (
            state.get("recovery_active") or state.get("recovery_requires_operator")
            or state.get("recovery_discrepancy_count") or state.get("recovery_status") in ("blocked", "checking", "error")
        )
        busy = has_unsettled_exchange_activity(conn, books_only=books_only)
    except (sqlite3.Error, ValueError, TypeError, OSError) as exc:
        raise HTTPException(
            503, "Cannot verify open positions. Check database health in Diagnostics and retry. Nothing changed."
        ) from exc
    exposed = bool(busy or state.get("recovery_position_count") or state.get("recovery_open_order_count"))
    if not (recovering or exposed):
        return
    if allow_setup and allow_setup(state, exposed):
        return
    if state.get("recovery_open_order_count"):
        raise HTTPException(
            409, "Startup recorded open orders. Verify them on the original account in Live Trades. "
            "After they clear, restart on that account to recheck orders before changing routing. Nothing changed.",
        )
    raise HTTPException(
        409, "Keep the current account and network while live positions or pending orders need them. "
        "Review Live Trades and finish reconciliation before changing routing. Nothing changed.",
    )


def guard_account_change(
    conn: sqlite3.Connection, before: dict, after: dict, *, key_changed: bool, removing_key: bool,
    derived_signer: bool = False, read_credentials: Callable[[], dict] | None = None,
    legacy_path: Callable[[], str] | None = None, selecting_network: bool = False,
    read_account_scope: Callable[[bool], str | None] | None = None,
) -> None:
    # Allow a missing credential to be restored and a signing agent to rotate for
    # the same owner. When the owner is implicit, the signer can be the account.
    owner = _address(before.get("hyperliquid_wallet"))
    owner_changed = owner != _address(after.get("hyperliquid_wallet"))
    signer_changed = _address(before.get("hyperliquid_api_address")) != _address(after.get("hyperliquid_api_address"))
    network_changed = before.get("hyperliquid_testnet") != after.get("hyperliquid_testnet")
    if selecting_network or network_changed or owner_changed or removing_key or (not owner and (key_changed or signer_changed)):
        def setup_preserves_account(state: dict, exposed: bool) -> bool:
            # An existing Settings wallet takes precedence over the environment.
            # Let its operator supply only the missing network. This never clears
            # the hold or permits replacing the wallet, signer or previous route.
            if (
                selecting_network and state.get("recovery_network_unconfirmed") is True
                and state.get("recovery_active") is True and state.get("recovery_requires_operator") is True
                and (owner or before.get("hyperliquid_has_key") or before.get("hyperliquid_api_address"))
                and not (owner_changed or signer_changed or key_changed or removing_key)
            ):
                testnet = after.get("hyperliquid_testnet") is True
                network = "testnet" if testnet else "mainnet"
                prior = state.get("recovery_network")
                expected = state.get("recovery_account_scope") or state.get("last_reconcile_scope")
                if exposed or expected:
                    # A network choice with outstanding orders can only restore
                    # the independently verified wallet and network together.
                    return bool(prior == network and expected and read_account_scope
                                and read_account_scope(testnet) == expected)
                return prior in (None, network)
            return (
                not exposed and key_changed and not removing_key and derived_signer and not owner and not owner_changed
                and not network_changed and after.get("hyperliquid_testnet") is True
                and not any(before.get(k) for k in (
                    "hyperliquid_has_key", "hyperliquid_api_address", "live_books_enabled",
                    "hyperliquid_long_book_address", "hyperliquid_short_book_address",
                ))
                and read_credentials is not None and legacy_path is not None
                and _unconfigured_testnet(state, read_credentials, legacy_path)
            )

        require_clear_route(conn, allow_setup=setup_preserves_account)


def guard_book_change(conn: sqlite3.Connection, before: dict, after: dict) -> None:
    enabled = bool(after.get("live_books_enabled"))
    toggled = bool(before.get("live_books_enabled")) != enabled
    basis_changed = enabled and bool(before.get("live_equity_include_master")) != bool(after.get("live_equity_include_master"))
    addresses = ("hyperliquid_long_book_address", "hyperliquid_short_book_address")
    if toggled or basis_changed or any(_address(before.get(key)) != _address(after.get(key)) for key in addresses):
        require_clear_route(conn, books_only=True)
