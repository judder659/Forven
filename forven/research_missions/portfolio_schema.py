"""Append-only, operator-local paper measurements and decisions."""

import sqlite3


def install_schema(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_portfolio_observations (
            sequence INTEGER PRIMARY KEY AUTOINCREMENT,
            id TEXT NOT NULL UNIQUE, cohort TEXT NOT NULL,
            window_start TEXT NOT NULL, window_end TEXT NOT NULL,
            metric_version TEXT NOT NULL, evidence_revision TEXT NOT NULL,
            body_json TEXT NOT NULL, created_at TEXT NOT NULL,
            UNIQUE(cohort,window_start,window_end,metric_version,evidence_revision)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_proposals (
            sequence INTEGER PRIMARY KEY AUTOINCREMENT,
            id TEXT NOT NULL, version INTEGER NOT NULL CHECK(version>0),
            issue_key TEXT NOT NULL, evidence_digest TEXT NOT NULL,
            prior_id TEXT NOT NULL REFERENCES research_portfolio_observations(id),
            current_id TEXT NOT NULL REFERENCES research_portfolio_observations(id),
            state TEXT NOT NULL CHECK(state IN ('open','dismissed','drafted')),
            reason TEXT, recheck_at TEXT,
            mission_id TEXT UNIQUE REFERENCES research_missions(id),
            created_at TEXT NOT NULL, expires_at TEXT NOT NULL,
            CHECK(prior_id<>current_id),
            CHECK((state='drafted')=(mission_id IS NOT NULL)),
            CHECK((state='dismissed')=(reason IS NOT NULL AND recheck_at IS NOT NULL)),
            UNIQUE(id,version), UNIQUE(issue_key,version)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_proposal_outcomes (
            mission_id TEXT PRIMARY KEY REFERENCES research_missions(id),
            observation_id TEXT NOT NULL REFERENCES research_portfolio_observations(id),
            outcome TEXT NOT NULL CHECK(outcome IN ('persisted','not_repeated','unresolved')),
            created_at TEXT NOT NULL
        )
    """)
    for table in ("research_portfolio_observations", "research_proposals", "research_proposal_outcomes"):
        for op in ("UPDATE", "DELETE"):
            conn.execute(f"""
                CREATE TRIGGER IF NOT EXISTS {table}_deny_{op} BEFORE {op} ON {table}
                BEGIN SELECT RAISE(ABORT,'Paper research records are append-only'); END
            """)
