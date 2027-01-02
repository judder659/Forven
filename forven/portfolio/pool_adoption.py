"""Explicit operator adoption of a verified pre-upgrade cohort."""

from __future__ import annotations

import sqlite3
import time
from datetime import datetime, timezone
from typing import Any

from forven.paper_integrity import increase_hold
from forven.portfolio.models import identity
from forven.portfolio.pool_access import version, write
from forven.portfolio.pool_receipts import APPROVALS, TRIALS, account, kv


def adoption(conn: sqlite3.Connection) -> dict[str, Any]:
    """Preview a one-time operator adoption of the verified pre-upgrade cohort."""
    from forven import position_caps
    from forven.portfolio import pool_upgrade as upgrade

    settings = kv(conn, "forven:settings")
    if settings.get("live_allocator") != "pool" or kv(conn, APPROVALS):
        raise ValueError("adoption_unavailable")
    network = kv(conn, "daemon_state")["exchange_account"]["network"]
    address = settings["hyperliquid_wallet"].strip().lower()
    scope = account(conn)
    before = upgrade.census(conn, network, address, time.time_ns() // 1_000_000)
    if before.scope != identity(upgrade.wallet_scope(network, address)):
        raise ValueError("wallet_changed")
    from forven.portfolio.book import account_scope

    if identity(account_scope(kv(conn, "daemon_state"))) != before.scope:
        raise ValueError("account_changed")
    caps = position_caps.read_caps(conn)
    grants = {}
    for r in conn.execute(
        "SELECT * FROM strategies WHERE stage IN ('live_graduated','live','deployed') ORDER BY id"
    ):
        row = dict(r)
        sid = row["id"]
        prior, binding = upgrade._admission(conn, row, before, caps.get(sid, {}))
        if hold := increase_hold(conn, sid):
            raise ValueError(hold)
        if not prior["_unlocked"] or sid in kv(conn, TRIALS):
            raise ValueError("existing_hold")
        grants[sid] = {
            "scope": scope,
            "version": version(row),
            "stage_at": row["stage_changed_at"],
            "proof": prior["binding"],
            "event": prior["admission_id"],
            "baseline": prior["baseline_id"],
            "contract": identity(binding),
            "previous_pct": prior["tier_pct"],
            "size_pct": 100,
            "kind": "retained",
        }
    if not grants or set(grants) != set(before.members):
        raise ValueError("cohort_changed")
    return grants


def adopt(conn: sqlite3.Connection, expected: str, *, actor: str) -> int:
    """Only an explicit operator authorization for this exact reviewed roster."""
    from forven.portfolio.ownership import incumbent_hold

    if not conn.in_transaction or actor != "operator" or incumbent_hold():
        raise ValueError("operator_transaction_required")
    grants = adoption(conn)
    if identity(grants) != expected:
        raise ValueError("adoption_changed")
    write(conn, APPROVALS, grants)
    write(
        conn,
        APPROVALS + ":receipt",
        {
            "roster": expected,
            "approved_at": datetime.now(timezone.utc).isoformat(),
            "actor": actor,
            "count": len(grants),
        },
    )
    return len(grants)
