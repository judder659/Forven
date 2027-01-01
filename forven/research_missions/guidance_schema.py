"""Immutable exposure records. No publication on upgrade or historical backfill."""

import sqlite3


def install(conn: sqlite3.Connection) -> None:
    # A reference is to one immutable version, never the latest by experiment.
    # Task and hypothesis retention must not rewrite the historical exposure.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_hypothesis_findings (
            hypothesis_id TEXT NOT NULL,
            task_id INTEGER NOT NULL,
            ordinal INTEGER NOT NULL CHECK(ordinal BETWEEN 0 AND 3),
            finding_id TEXT NOT NULL REFERENCES research_findings(id),
            reason TEXT NOT NULL CHECK(reason IN ('matching_scope','contrary_scope_match')),
            PRIMARY KEY(hypothesis_id,ordinal),
            UNIQUE(hypothesis_id,finding_id)
        )
    """)
    for operation in ("UPDATE", "DELETE"):
        conn.execute(f"""
            CREATE TRIGGER IF NOT EXISTS research_hypothesis_findings_deny_{operation}
            BEFORE {operation} ON research_hypothesis_findings
            BEGIN SELECT RAISE(ABORT,'Research citations are append-only'); END
        """)
