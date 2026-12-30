"""Additive SQLite schema for model call admission and reconciliation."""

import sqlite3


def _invalid_time(stamp: str) -> str:
    # Numeric-only strings are treated as Julian days by SQLite. They are
    # never written by our ledger. Validate the date before a range filter.
    day = f"substr({stamp},1,10)"
    return (
        f"CASE WHEN {day} GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]' "
        f"THEN date({day},'+0 days') IS NOT {day} OR julianday({stamp}) IS NULL ELSE 1 END"
    )


_TASK_STAMP = "COALESCE(completed_at,started_at,created_at)"
_LEGACY_USAGE = "cost_usd<>0 OR input_tokens<>0 OR output_tokens<>0"
_BAD_DATES = {
    "agent_model_calls": _invalid_time("created_at"),
    "agent_spend_daily": f"length(day)<>10 OR {_invalid_time('day')}",
    "agent_call_reservations": f"state NOT IN ('settled','released') AND {_invalid_time('requested_at')}",
    "agent_tasks": f"({_LEGACY_USAGE}) AND {_invalid_time(_TASK_STAMP)}",
}


def require_ledger_dates(conn: sqlite3.Connection) -> None:
    """An undated charge cannot safely be assigned to any particular day."""
    for table, predicate in _BAD_DATES.items():
        if table == "agent_tasks":
            predicate += " AND NOT EXISTS (SELECT 1 FROM agent_model_calls WHERE task_id=agent_tasks.id)"
        if conn.execute(f"SELECT 1 FROM {table} WHERE {predicate} LIMIT 1").fetchone():
            raise ValueError("Agent billing contains an invalid date")


def install_schema(conn: sqlite3.Connection) -> None:
    """Add the call journal without rewriting any existing usage or task rows."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS agent_call_reservations (
            id TEXT PRIMARY KEY,
            task_id INTEGER NOT NULL,
            agent_id TEXT NOT NULL,
            provider TEXT NOT NULL,
            model_id TEXT NOT NULL,
            requested_at TEXT NOT NULL,
            max_cost_microusd INTEGER CHECK (max_cost_microusd >= 0),
            capped INTEGER NOT NULL CHECK (capped IN (0, 1)),
            state TEXT NOT NULL CHECK (state IN (
                'pending', 'held', 'released', 'settled', 'unverified', 'overrun'
            )),
            reason TEXT,
            updated_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_agent_call_reservation_task
        ON agent_call_reservations(task_id, state)
    """)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(agent_tasks)")}
    full_tasks = {"created_at", "started_at", "completed_at", "input_tokens", "output_tokens", "cost_usd"} <= columns
    if full_tasks:
        conn.execute(f"""
            CREATE INDEX IF NOT EXISTS idx_agent_task_billing_time
            ON agent_tasks ({_TASK_STAMP}) WHERE {_LEGACY_USAGE}
        """)
    # Keep malformed rows searchable without a full ledger scan on each
    # provider attempt. Older migration fixtures can have only partial tables.
    for table, predicate in _BAD_DATES.items():
        if table == "agent_tasks" and not full_tasks:
            continue
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
            conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{table}_invalid_time ON {table}(1) WHERE {predicate}")
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_agent_call_reservation_open
        ON agent_call_reservations(state, requested_at) WHERE state <> 'settled'
    """)
