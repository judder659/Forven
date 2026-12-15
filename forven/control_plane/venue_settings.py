"""Protect the account needed for reconciliation while applying Settings."""
from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Callable
from pathlib import Path

from fastapi import HTTPException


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
    allow_initial_testnet: Callable[[dict], bool] | None = None,
) -> None:
    """Called under the same SQLite writer lock as the subsequent settings change.

    A live reservation may have neither a fill nor an order ID. An unrecognised
    execution type must not make a legacy or recovering position disappear.
    """
    try:
        row = conn.execute("SELECT value FROM kv WHERE key = ?", ("daemon_state",)).fetchone()
        state = json.loads(row[0]) if row is not None else {}
        if not isinstance(state, dict):
            raise ValueError("Invalid daemon recovery state")
        recovering = state.get("recovery_active") or state.get("recovery_requires_operator")
        busy = conn.execute(
            """SELECT 1 FROM (
                   SELECT execution_type, book FROM trades
                    WHERE status IN ('OPEN', 'PENDING', 'PENDING_OPEN', 'OPENING', 'SUBMITTED', 'CLOSING')
                   UNION ALL
                   SELECT execution_type, book FROM portfolio_positions
               )
               WHERE LOWER(TRIM(COALESCE(execution_type, ''))) NOT IN ('paper', 'paper_challenger', 'replay')
                 AND (? = 0 OR LOWER(TRIM(COALESCE(book, ''))) NOT IN ('', 'main'))
               LIMIT 1""",
            (int(books_only),),
        ).fetchone()
    except (sqlite3.Error, ValueError, TypeError, OSError) as exc:
        raise HTTPException(
            503, "Cannot verify open positions. Check database health in Diagnostics and retry. Nothing changed."
        ) from exc
    if busy or (recovering and not (allow_initial_testnet and allow_initial_testnet(state))):
        raise HTTPException(
            409, "Keep the current account and network while live positions or pending orders need them. "
            "Review Live Trades and finish reconciliation before changing routing. Nothing changed.",
        )


def guard_account_change(
    conn: sqlite3.Connection, before: dict, after: dict, *, key_changed: bool, removing_key: bool,
    derived_signer: bool = False, read_credentials: Callable[[], dict] | None = None,
    legacy_path: Callable[[], str] | None = None,
) -> None:
    # Allow a missing credential to be restored and a signing agent to rotate for
    # the same owner. When the owner is implicit, the signer can be the account.
    owner = _address(before.get("hyperliquid_wallet"))
    owner_changed = owner != _address(after.get("hyperliquid_wallet"))
    signer_changed = _address(before.get("hyperliquid_api_address")) != _address(after.get("hyperliquid_api_address"))
    network_changed = before.get("hyperliquid_testnet") != after.get("hyperliquid_testnet")
    if network_changed or owner_changed or removing_key or (not owner and (key_changed or signer_changed)):
        def first_testnet_key(state: dict) -> bool:
            return (
                key_changed and not removing_key and derived_signer and not owner and not owner_changed
                and not network_changed and after.get("hyperliquid_testnet") is True
                and not any(before.get(k) for k in (
                    "hyperliquid_has_key", "hyperliquid_api_address", "live_books_enabled",
                    "hyperliquid_long_book_address", "hyperliquid_short_book_address",
                ))
                and read_credentials is not None and legacy_path is not None
                and _unconfigured_testnet(state, read_credentials, legacy_path)
            )

        require_clear_route(conn, allow_initial_testnet=first_testnet_key)


def guard_book_change(conn: sqlite3.Connection, before: dict, after: dict) -> None:
    disabled = bool(before.get("live_books_enabled")) and not after.get("live_books_enabled")
    addresses = ("hyperliquid_long_book_address", "hyperliquid_short_book_address")
    if disabled or any(_address(before.get(key)) != _address(after.get(key)) for key in addresses):
        require_clear_route(conn, books_only=True)
