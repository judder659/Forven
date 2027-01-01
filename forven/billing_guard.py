"""Guard the optional profile-wide daily budget for agent model calls.

The default remains uncapped. Under a positive cap the worker must also
reserve the specific call atomically before dispatch. This read-only check
only tells the scheduler when to hold a task.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import logging
import math
import sqlite3

from forven.agent_billing_schema import require_ledger_dates
from forven.agent_spend import (
    _UNPRICED_IN_PER_MILLION_USD as _UNPRICED_IN_PER_MILLION_USD,
    _UNPRICED_OUT_PER_MILLION_USD as _UNPRICED_OUT_PER_MILLION_USD,
    Spend,
    daily_spend,
    utc_now,
)
from forven.db import get_db, kv_get

log = logging.getLogger("forven.billing_guard")

_SETTINGS_KEY = "forven:settings"
_CAP_SETTING = "agent_daily_cost_cap_usd"
# Default: NO daily cap. This is a personal, single-operator autonomous system —
# the operator manages their own API spend and does NOT want the pipeline
# throttled by a cost ceiling. The guard stays available as an OPT-IN: set
# settings.agent_daily_cost_cap_usd to a positive USD value to enable it.
_DEFAULT_CAP_USD = 0.0


def get_daily_cost_cap() -> float:
    """No setting means disabled. A configuration read error is not consent."""
    settings = kv_get(_SETTINGS_KEY, {})
    if not isinstance(settings, dict):
        raise ValueError("Invalid settings")
    value = settings.get(_CAP_SETTING, _DEFAULT_CAP_USD)
    if isinstance(value, bool):
        raise ValueError("Invalid daily cap")
    cap = float(value)
    if not math.isfinite(cap):
        raise ValueError("Invalid daily cap")
    return max(0.0, cap)


def planning_hold(conn: sqlite3.Connection) -> bool:
    """A dispute survives daily resets, even if the original charge was released."""
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='research_planning_calls'"
    ).fetchone():
        return False  # The profile can predate the optional planning journal.
    from forven.research_missions import planning_ledger

    return planning_ledger.profile_hold(conn)


def _today(conn: sqlite3.Connection, now: datetime | None = None) -> Spend:
    if not conn.in_transaction:
        conn.execute("BEGIN")
    require_ledger_dates(conn)
    start = (now or utc_now()).replace(hour=0, minute=0, second=0, microsecond=0)
    spend = Spend()
    for value in daily_spend(conn, start, start + timedelta(days=1)).values():
        spend.include(value)
    if not spend.unknown and planning_hold(conn):
        spend.unknown = 1
    return spend


def get_spend_today() -> float:
    """Known spend, including legacy tasks without metered receipts."""
    with get_db() as conn:
        return _today(conn).recorded


def get_unpriced_spend_today() -> float:
    """Additional attribution for unpriced usage, excluding known free routes."""
    with get_db() as conn:
        return _today(conn).estimated


def check_daily_cost_cap() -> tuple[bool, str]:
    """Return a safe scheduling decision without masking failed reads as $0."""
    try:
        cap = get_daily_cost_cap()
        if cap <= 0:
            return True, "no cap configured"
        with get_db() as conn:
            usage = _today(conn)
    except Exception:
        log.warning("Agent budget unavailable. Holding paid calls until the ledger can be read.")
        return False, "Daily LLM budget unavailable. Check settings and usage records before retrying."
    if usage.unknown:
        return False, "Daily LLM spend unavailable. Reconcile unknown provider usage before retrying."
    spent = usage.total + usage.reserved / 1_000_000
    suffix = f" (incl. ${usage.estimated:.2f} estimated for unpriced models)" if usage.estimated > 0 else ""
    if usage.reserved:
        suffix += f" (${usage.reserved / 1_000_000:.6f} reserved)"
    if spent >= cap:
        return False, (
            f"Daily LLM cost cap reached: ${spent:.2f} spent{suffix} >= ${cap:.2f} cap. "
            "Agent tasks are paused until tomorrow or until the cap is raised "
            f"(settings.{_CAP_SETTING})."
        )
    return True, f"within cap: ${spent:.2f}/${cap:.2f}{suffix}"


__all__ = [
    "check_daily_cost_cap",
    "get_daily_cost_cap",
    "get_spend_today",
    "get_unpriced_spend_today",
]
