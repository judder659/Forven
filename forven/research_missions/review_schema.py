"""Additive storage. Historical Phase 1 declarations are left byte-for-byte intact."""

import sqlite3


def install_schema(conn: sqlite3.Connection) -> None:
    # The extension is present only on newly approved subjects. Old rows have no
    # inferred declaration. A review has its own spend owner and never reopens
    # the measured experiment to pay for an extra call.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_studies (
            mission_id TEXT PRIMARY KEY REFERENCES research_missions(id),
            schema_version INTEGER NOT NULL CHECK(schema_version=2),
            subject TEXT NOT NULL CHECK(subject IN ('strategy','setting','review')),
            study_json TEXT,
            CHECK((subject='setting')=(study_json IS NOT NULL))
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_assessments (
            experiment_id TEXT PRIMARY KEY REFERENCES research_experiments(id),
            plan_digest TEXT NOT NULL, input_digest TEXT NOT NULL,
            check_version INTEGER NOT NULL, diagnostics_json TEXT NOT NULL,
            packet_json TEXT NOT NULL, packet_digest TEXT NOT NULL, created_at TEXT NOT NULL,
            UNIQUE(experiment_id,packet_digest)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_reviews (
            id TEXT PRIMARY KEY, experiment_id TEXT NOT NULL, packet_digest TEXT NOT NULL,
            mission_id TEXT NOT NULL UNIQUE REFERENCES research_missions(id),
            attempt_id TEXT NOT NULL UNIQUE REFERENCES research_attempts(id),
            reviewer TEXT NOT NULL, route TEXT NOT NULL, model TEXT NOT NULL,
            independence TEXT NOT NULL, created_at TEXT NOT NULL,
            FOREIGN KEY(experiment_id,packet_digest) REFERENCES research_assessments(experiment_id,packet_digest)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_review_experiment ON research_reviews(experiment_id,created_at)")
    # Persist a bounded, validated first response with its provider receipt.
    # Nothing is exposed as a review until the charge and authority are verified.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_review_returns (
            review_id TEXT PRIMARY KEY REFERENCES research_reviews(id),
            receipt_id TEXT NOT NULL UNIQUE REFERENCES research_reservations(id),
            response_json TEXT NOT NULL CHECK(length(response_json)<=5000),
            response_digest TEXT NOT NULL, received_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_review_reports (
            review_id TEXT PRIMARY KEY REFERENCES research_reviews(id),
            receipt_id TEXT NOT NULL UNIQUE REFERENCES research_reservations(id),
            body_json TEXT NOT NULL, body_digest TEXT NOT NULL, completed_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_objections (
            id TEXT PRIMARY KEY, review_id TEXT NOT NULL REFERENCES research_review_reports(review_id),
            kind TEXT NOT NULL CHECK(kind IN ('defect','concern','open_question')),
            severity TEXT NOT NULL CHECK(severity IN ('material','minor')),
            claim TEXT NOT NULL, rationale TEXT NOT NULL, suggested_check TEXT NOT NULL,
            evidence_json TEXT NOT NULL, UNIQUE(review_id,id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_review_responses (
            id TEXT PRIMARY KEY, review_id TEXT NOT NULL, objection_id TEXT NOT NULL,
            actor TEXT NOT NULL, action TEXT NOT NULL CHECK(action IN
                ('respond','resolved','refuted','accepted_risk','escalated')),
            reason TEXT NOT NULL, evidence_json TEXT NOT NULL, created_at TEXT NOT NULL,
            FOREIGN KEY(review_id,objection_id) REFERENCES research_objections(review_id,id)
        )
    """)
    conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_review_round
        ON research_review_responses(objection_id, (action='respond'))
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_review_commands (
            experiment_id TEXT NOT NULL REFERENCES research_experiments(id),
            command_id TEXT NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL,
            expected_version INTEGER NOT NULL, request_digest TEXT NOT NULL,
            response_json TEXT NOT NULL, reason TEXT NOT NULL, created_at TEXT NOT NULL,
            PRIMARY KEY(experiment_id,actor,command_id)
        )
    """)
    for table in (
        "research_studies", "research_assessments", "research_reviews", "research_review_returns", "research_review_reports",
        "research_objections", "research_review_responses", "research_review_commands",
    ):
        for operation in ("UPDATE", "DELETE"):
            conn.execute(f"""
                CREATE TRIGGER IF NOT EXISTS {table}_deny_{operation} BEFORE {operation} ON {table}
                BEGIN SELECT RAISE(ABORT,'Research review history is append-only'); END
            """)
