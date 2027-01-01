"""Profile-local mandates. The historical origin column identifies the owning profile."""

import sqlite3


def install_initiator(conn: sqlite3.Connection) -> None:
    if "initiator" not in {row[1] for row in conn.execute("PRAGMA table_info(research_missions)")}:
        conn.execute("""ALTER TABLE research_missions ADD COLUMN initiator TEXT NOT NULL DEFAULT 'operator'
                      CHECK(initiator IN ('operator','assisted','autonomous'))""")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS research_preserve_initiator BEFORE UPDATE OF initiator ON research_missions
        BEGIN SELECT RAISE(ABORT,'Research initiation is immutable'); END""")


def install_schema(conn: sqlite3.Connection) -> None:
    install_initiator(conn)
    conn.execute("""CREATE TABLE IF NOT EXISTS research_decisions (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,
        scope TEXT NOT NULL CHECK(scope IN ('synthetic','queue_replay','paper_gap','btc_overlap','btc_range_gap')),
        source_id TEXT NOT NULL, source_version INTEGER NOT NULL, source_at TEXT NOT NULL,
        evidence_digest TEXT NOT NULL, rule_digest TEXT NOT NULL, content_json TEXT NOT NULL,
        mode TEXT NOT NULL CHECK(mode IN ('assisted','autonomous')),
        policy_version INTEGER NOT NULL, policy_digest TEXT NOT NULL, grant_id TEXT NOT NULL,
        created_at TEXT NOT NULL, expires_at TEXT NOT NULL, brain_id INTEGER NOT NULL UNIQUE,
        UNIQUE(scope,source_id,source_version)
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS research_decision_events (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT,
        decision_id TEXT NOT NULL REFERENCES research_decisions(id), version INTEGER NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('pending','accepted','rejected','expired','dispatched','held','completed','stopped')),
        reason TEXT NOT NULL, created_at TEXT NOT NULL,
        UNIQUE(decision_id,version)
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS research_mandates (
        mission_id TEXT PRIMARY KEY NOT NULL REFERENCES research_missions(id),
        decision_id TEXT UNIQUE NOT NULL REFERENCES research_decisions(id),
        created_at TEXT NOT NULL
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS research_acceptance_receipts (
        decision_id TEXT PRIMARY KEY NOT NULL REFERENCES research_decisions(id),
        request_digest TEXT NOT NULL, response_json TEXT NOT NULL
    )""")
    for table in ('research_decisions','research_decision_events','research_mandates','research_acceptance_receipts'):
        for operation in ('UPDATE','DELETE'):
            conn.execute(f"""CREATE TRIGGER IF NOT EXISTS {table}_deny_{operation}
                BEFORE {operation} ON {table} BEGIN SELECT RAISE(ABORT,'Preserve coordination history'); END""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_research_grant ON research_decisions(policy_version,sequence)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_research_actions ON research_decision_events(state,sequence)")
    conn.execute("""CREATE TABLE IF NOT EXISTS research_runner_slots (
        singleton INTEGER PRIMARY KEY CHECK(singleton=1), version INTEGER NOT NULL,
        checked_at TEXT NOT NULL, token TEXT NOT NULL, result TEXT NOT NULL,
        CHECK(result IN ('running','completed','failed'))
    )""")


def extend_scopes(conn: sqlite3.Connection) -> None:
    """Widen only the scope enums. Keep all IDs, history and FK checks on upgrade."""
    # SQLite cannot add one value to an inline CHECK. Copy the three child
    # journals as well so their FKs never point at a renamed decision table.
    tables = ("research_decisions", "research_decision_events", "research_mandates",
              "research_acceptance_receipts", "research_grant_usage")
    definitions = dict(conn.execute(
        "SELECT name,sql FROM sqlite_master WHERE type='table' AND name IN ('research_decisions','research_grant_usage')"
    ))
    if len(definitions) != 2:
        raise sqlite3.IntegrityError("Missing research authority journals.")
    if all("'btc_overlap'" in sql and "'btc_range_gap'" in sql for sql in definitions.values()):
        return
    from forven.research_missions.authority_schema import install_grants

    def attached_objects() -> set[tuple[str, str, str]]:
        return {
            (table, kind, name)
            for table, kind, name in conn.execute(
                "SELECT tbl_name,type,name FROM sqlite_master WHERE type IN ('trigger','index') AND sql IS NOT NULL"
            ) if table in tables
        }

    conn.execute("SAVEPOINT extend_research_scope")
    try:
        original_objects = attached_objects()
        for table in tables:
            conn.execute(f"CREATE TEMP TABLE saved_{table} AS SELECT * FROM {table}")
        for table in reversed(tables):
            conn.execute(f"DROP TABLE {table}")
        install_schema(conn)
        install_grants(conn)
        if original_objects - attached_objects():
            raise sqlite3.IntegrityError("Unexpected research index or trigger. Preserve the previous schema.")
        for table in tables:
            old = [r[1] for r in conn.execute(f"PRAGMA table_info(saved_{table})")]
            if old != [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]:
                raise sqlite3.IntegrityError(f"Unexpected column layout for {table}.")
            conn.execute(f"INSERT INTO {table} SELECT * FROM saved_{table}")
            if conn.execute(f"PRAGMA foreign_key_check({table})").fetchone():
                raise sqlite3.IntegrityError(f"Broken research link in {table}.")
            conn.execute(f"DROP TABLE saved_{table}")
    except Exception:
        conn.execute("ROLLBACK TO extend_research_scope")
        raise
    finally:
        conn.execute("RELEASE extend_research_scope")
