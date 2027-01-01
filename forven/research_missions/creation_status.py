"""Read the current creation owner without loading either scheduler."""

import sqlite3

CREATION_JOB = "forven-strategy-creation"


def latest(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM research_creation_handoffs ORDER BY version DESC LIMIT 1").fetchone()


def status(conn: sqlite3.Connection) -> dict:
    last = latest(conn)
    enabled = conn.execute(
        "SELECT enabled FROM scheduler_jobs WHERE id=? AND command='strategy-creation'",
        (CREATION_JOB,),
    ).fetchone()
    held = last and last["owner"] == "missions"
    return {
        "owner": last["owner"] if last else "legacy",
        "version": last["version"] if last else 0,
        "enabled": bool(enabled[0]) if enabled and enabled[0] in (0, 1) else None,
        "policy_version": last["policy_version"] if held else None,
    }
