"""Read scoped pool receipts without loading live authorization or upgrade workflows."""

from __future__ import annotations

import json
import sqlite3

from forven.portfolio.models import identity

APPROVALS = "forven:pool:admissions:v1"
TRIALS = "forven:first_live_trials"


def kv(conn: sqlite3.Connection, key: str) -> dict:
    row = conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    if row is None:
        return {}
    data = json.loads(row[0])
    if not isinstance(data, dict):
        raise ValueError("invalid_source")
    return data


def account(conn: sqlite3.Connection) -> str:
    data = kv(conn, "daemon_state").get("exchange_account") or {}
    tag = data.get("account_scope")
    if (
        not tag
        or data.get("network") not in ("mainnet", "testnet")
        or data.get("degraded")
        or data.get("exposure_verified") is not True
    ):
        raise ValueError("account_unverified")
    return identity(data["network"], tag)


def reporting_stages(
    conn: sqlite3.Connection, members: set[str],
) -> dict[str, tuple[str, str | None]] | None:
    """Current allocation labels for observers only. Never authorize orders here.

    Historical probation rows can still carry an old tier after adoption.
    Preserve frozen decisions, but label current observations by their scoped
    admission and trial receipts. A missing grant never implies full size.
    """
    if kv(conn, "forven:settings").get("live_allocator") != "pool":
        return None
    labels: dict[str, tuple[str, str | None]] = {}
    try:
        scope = account(conn)
        grants, trials = kv(conn, APPROVALS), kv(conn, TRIALS)
        for sid in members:
            grant = grants.get(sid)
            if not isinstance(grant, dict) or grant.get("scope") != scope or not grant.get("proof"):
                continue
            trial = trials.get(sid)
            if grant.get("kind") == "retained" and grant.get("size_pct") == 100 and not trial:
                labels[sid] = ("graduated", "100")
            elif grant.get("kind") == "trial" and isinstance(trial, dict):
                if trial.get("entered_at") != grant.get("stage_at"):
                    continue
                tier = trial.get("tier_pct")
                if (trial.get("state") == "verified" and trial.get("receipts")
                        and trial.get("settlement") == identity(trial["receipts"])):
                    labels[sid] = ("graduated", "100")
                elif (trial.get("state") == "pending_trial"
                      and type(tier) in (int, float) and 0 < tier <= 100
                      and type(grant.get("size_pct")) in (int, float) and tier == grant["size_pct"]):
                    labels[sid] = ("first_live_check", str(tier))
    except (ValueError, TypeError, KeyError):
        return {}
    return labels
