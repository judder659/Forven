"""Research shadow tables and invariants. Migration code must not initialize the runtime."""

import sqlite3


def install_signals(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_shadow_signals (
            sequence INTEGER PRIMARY KEY AUTOINCREMENT,
            subject TEXT NOT NULL, version INTEGER NOT NULL CHECK(version>0),
            mission_id TEXT REFERENCES research_missions(id), code TEXT NOT NULL,
            fingerprint TEXT NOT NULL CHECK(length(fingerprint)=64), created_at TEXT NOT NULL,
            CHECK((subject='creation' AND mission_id IS NULL) OR (mission_id IS NOT NULL AND mission_id=subject))
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_shadow_subject ON research_shadow_signals(subject,sequence)")
    # A backlog may delay delivery past the freshness window. Preserve the
    # original event time while tracking subsequent identical observations.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_shadow_seen (
            subject TEXT PRIMARY KEY, sequence INTEGER NOT NULL REFERENCES research_shadow_signals(sequence),
            last_at TEXT NOT NULL
        )
    """)
    for op in ("UPDATE", "DELETE"):
        conn.execute(f"""
            CREATE TRIGGER IF NOT EXISTS research_shadow_signals_deny_{op} BEFORE {op} ON research_shadow_signals
            BEGIN SELECT RAISE(ABORT,'Shadow observations are append-only'); END
        """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_shadow_pressure (
            id INTEGER PRIMARY KEY CHECK(id=1), code TEXT NOT NULL, fingerprint TEXT NOT NULL,
            first_at TEXT NOT NULL, last_at TEXT NOT NULL, confirmed INTEGER NOT NULL CHECK(confirmed IN (0,1))
        )
    """)


def install_clock(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_shadow_clock (
            id INTEGER PRIMARY KEY CHECK(id=1),
            started_at TEXT NOT NULL,
            result TEXT NOT NULL CHECK(result IN ('running','checked','failed')),
            token TEXT,
            CHECK((result='running')=(token IS NOT NULL))
        )
    """)
