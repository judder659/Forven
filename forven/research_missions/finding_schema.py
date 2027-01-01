"""Private history only. A future publication decision needs a separate authority."""

import sqlite3


def install_schema(conn: sqlite3.Connection) -> None:
    # Keep the original evidence and review as the source of truth. Never
    # backfill on upgrade or take a dependency on a task, model or live roster.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_finding_imports (
            preview_digest TEXT PRIMARY KEY NOT NULL,
            scope_digest TEXT NOT NULL,
            saved INTEGER NOT NULL CHECK(saved BETWEEN 1 AND 20),
            created_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_findings (
            sequence INTEGER PRIMARY KEY AUTOINCREMENT,
            id TEXT NOT NULL UNIQUE,
            experiment_id TEXT NOT NULL REFERENCES research_assessments(experiment_id),
            version INTEGER NOT NULL CHECK(version > 0),
            previous_id TEXT,
            visibility TEXT NOT NULL CHECK(visibility='operator_history'),
            review_id TEXT REFERENCES research_reviews(id),
            review_version INTEGER NOT NULL CHECK(review_version > 0),
            evidence_digest TEXT NOT NULL,
            measured_at TEXT NOT NULL,
            preview_digest TEXT NOT NULL REFERENCES research_finding_imports(preview_digest),
            UNIQUE(experiment_id,version),
            UNIQUE(experiment_id,id),
            UNIQUE(experiment_id,review_version,evidence_digest),
            FOREIGN KEY(experiment_id,previous_id) REFERENCES research_findings(experiment_id,id),
            CHECK((version=1)=(previous_id IS NULL))
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_finding_evidence (
            finding_id TEXT NOT NULL REFERENCES research_findings(id),
            ordinal INTEGER NOT NULL CHECK(ordinal >= 0),
            evidence_id TEXT NOT NULL REFERENCES research_evidence(id),
            PRIMARY KEY(finding_id,ordinal),
            UNIQUE(finding_id,evidence_id)
        )
    """)
    for table in ("research_finding_imports", "research_findings", "research_finding_evidence"):
        for operation in ("UPDATE", "DELETE"):
            conn.execute(f"""
                CREATE TRIGGER IF NOT EXISTS {table}_deny_{operation} BEFORE {operation} ON {table}
                BEGIN SELECT RAISE(ABORT,'Research history is append-only'); END
            """)


def install_corrections(conn: sqlite3.Connection) -> None:
    """An operator flag concerns one immutable version. It grants no review authority."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_finding_corrections (
            finding_id TEXT PRIMARY KEY NOT NULL REFERENCES research_findings(id),
            reason TEXT NOT NULL CHECK(reason IN ('measurement','scope','source')),
            created_at TEXT NOT NULL
        )
    """)
    for operation in ("UPDATE", "DELETE"):
        conn.execute(f"""
            CREATE TRIGGER IF NOT EXISTS research_finding_corrections_deny_{operation}
            BEFORE {operation} ON research_finding_corrections
            BEGIN SELECT RAISE(ABORT,'Research corrections are append-only'); END
        """)
