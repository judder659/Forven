"""Evidence from the daemon's public projection. No credentials, account refresh or order access."""

from __future__ import annotations

import sqlite3
import time

from forven import db
from forven.portfolio.book import MAX_ACCOUNT_AGE_MS, reconciliation_hold, timestamp
from forven.portfolio.pool_receipts import kv
from forven.price_snapshot import PRICE_MAX_AGE_SECONDS


def mainnet_recovery_scope(conn: sqlite3.Connection | None = None) -> str | None:
    """Return the routing fingerprint only while fresh account and recovery records agree."""
    try:
        if conn is None:
            # The runtime callback may be running inside a short claim or
            # publication transaction. Drop this poll on contention.
            with db.get_db_best_effort(timeout_seconds=0.05) as reader:
                state = kv(reader, "daemon_state")
        else:
            state = kv(conn, "daemon_state")
        if not isinstance(state, dict) or state.get("running") is not True:
            return None
        account = state.get("exchange_account")
        if not isinstance(account, dict):
            return None
        scope = account.get("account_scope")
        # Successful startup clears recovery_account_scope. The full account
        # reconciliation persists last_reconcile_scope, checked by reconciliation_hold.
        if (
            not isinstance(scope, str) or not scope.strip()
            or state.get("recovery_account_scope") not in (None, scope)
            or state.get("recovery_active") is not False
            or state.get("recovery_requires_operator") is not False
            or type(state.get("recovery_discrepancy_count")) is not int
            or state["recovery_discrepancy_count"] != 0
            or account.get("network") != "mainnet"
            or account.get("source") not in ("exchange", "books_only", "books_aggregate")
            or account.get("degraded", False) is not False
        ):
            return None
        now = time.time_ns() // 1_000_000
        tick = timestamp(state.get("last_tick_ts"))
        synced = timestamp(account.get("synced_at"))
        if (tick is None or not 0 <= now - tick <= PRICE_MAX_AGE_SECONDS * 1000
                or synced is None or not 0 <= now - synced <= MAX_ACCOUNT_AGE_MS
                or reconciliation_hold(state, account, now)):
            return None
        return scope
    except Exception:
        # Missing/unreadable state cannot prove authority. Keep profile data out of logs.
        return None


def mainnet_recovery_ready(conn: sqlite3.Connection | None = None) -> bool:
    return mainnet_recovery_scope(conn) is not None
