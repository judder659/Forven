"""Historical reference tables. Independent of the importer and policy services."""

import sqlite3


def install_schema(conn: sqlite3.Connection) -> None:
    # No FK into legacy tables. Their deletion and reset must remain possible.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_historical_imports (
            preview_digest TEXT PRIMARY KEY NOT NULL,
            scope_digest TEXT NOT NULL,
            created_at TEXT NOT NULL,
            saved INTEGER NOT NULL CHECK(saved BETWEEN 1 AND 20)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_historical_references (
            id TEXT PRIMARY KEY NOT NULL,
            preview_digest TEXT NOT NULL REFERENCES research_historical_imports(preview_digest)
        )
    """)
    for table in ("research_historical_imports", "research_historical_references"):
        for operation in ("UPDATE", "DELETE"):
            conn.execute(f"""
                CREATE TRIGGER IF NOT EXISTS {table}_deny_{operation} BEFORE {operation} ON {table}
                BEGIN SELECT RAISE(ABORT, 'Historical references are append-only'); END
            """)
