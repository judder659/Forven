"""Research authority tables and invariants. Migration code must not initialize the runtime."""

import sqlite3


def install_ownership(conn: sqlite3.Connection) -> None:
    """Only an empty journal and its own immutability triggers on upgrade."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_creation_handoffs (
            version INTEGER PRIMARY KEY CHECK(version>0),
            owner TEXT NOT NULL CHECK(owner IN ('legacy','missions')),
            policy_version INTEGER NOT NULL, grant_id TEXT NOT NULL,
            schedule_digest TEXT NOT NULL, saved_enabled INTEGER NOT NULL CHECK(saved_enabled IN (0,1)),
            changed_at TEXT NOT NULL
        )
    """)
    for op in ("UPDATE", "DELETE"):
        conn.execute(f"""
            CREATE TRIGGER IF NOT EXISTS research_creation_keep_{op} BEFORE {op} ON research_creation_handoffs
            BEGIN SELECT RAISE(ABORT,'Keep creation handoff history'); END
        """)


def install_assignments(conn: sqlite3.Connection) -> None:
    """Backfill once, then handle normal inserts, replacements and id reuse."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_worker_identities (
            agent_id TEXT PRIMARY KEY NOT NULL,
            identity TEXT NOT NULL UNIQUE CHECK(length(identity)=32),
            revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>0)
        )
    """)
    conn.execute("""
        INSERT OR IGNORE INTO research_worker_identities(agent_id, identity)
        SELECT id, lower(hex(randomblob(16))) FROM agents WHERE id IS NOT NULL
    """)
    # SQLite need not run a DELETE trigger for INSERT OR REPLACE. Clear the
    # previous mapping on every insertion, including replacement under the same id.
    for event, columns in (("INSERT", ""), ("UPDATE OF id", "DELETE FROM research_worker_identities WHERE agent_id=OLD.id;")):
        condition = "WHEN OLD.id IS NOT NEW.id" if columns else ""
        conn.execute(f"""
            CREATE TRIGGER IF NOT EXISTS research_worker_new_{event.split()[0]}
            AFTER {event} ON agents {condition}
            BEGIN
                {columns}
                DELETE FROM research_worker_identities WHERE agent_id=NEW.id;
                INSERT INTO research_worker_identities(agent_id, identity)
                SELECT NEW.id, lower(hex(randomblob(16))) WHERE NEW.id IS NOT NULL;
            END
        """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS research_worker_retired AFTER DELETE ON agents
        BEGIN DELETE FROM research_worker_identities WHERE agent_id=OLD.id; END
    """)
    # An intervening disable or provider change invalidates a claim even if
    # the operator later restores the old values. Display-name edits do not.
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS research_worker_edited
        AFTER UPDATE OF enabled,model,model_id,instructions,role ON agents
        WHEN OLD.enabled IS NOT NEW.enabled OR OLD.model IS NOT NEW.model OR OLD.model_id IS NOT NEW.model_id
             OR OLD.instructions IS NOT NEW.instructions OR OLD.role IS NOT NEW.role
        BEGIN UPDATE research_worker_identities SET revision=revision+1 WHERE agent_id=NEW.id; END
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_worker_bindings (
            identity TEXT NOT NULL, version INTEGER NOT NULL CHECK(version>0),
            enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
            preference INTEGER NOT NULL CHECK(preference BETWEEN 0 AND 1000),
            changed_at TEXT NOT NULL, PRIMARY KEY(identity, version)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_worker_assignments (
            decision_id TEXT PRIMARY KEY NOT NULL, operation TEXT NOT NULL CHECK(operation IN ('comparison','research')),
            version INTEGER NOT NULL, agent_id TEXT NOT NULL, identity TEXT NOT NULL, binding_version INTEGER NOT NULL,
            configuration_digest TEXT NOT NULL, evidence_digest TEXT NOT NULL, policy_version INTEGER NOT NULL,
            grant_id TEXT, mission_id TEXT, attempt_id TEXT UNIQUE, task_id INTEGER UNIQUE,
            assigned_at TEXT NOT NULL, alternatives TEXT NOT NULL, ended_at TEXT,
            CHECK((operation='comparison' AND mission_id IS NOT NULL AND attempt_id IS NOT NULL AND task_id IS NOT NULL)
                OR (operation='research' AND attempt_id IS NULL AND task_id IS NULL))
        )
    """)
    conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS research_worker_exclusive
        ON research_worker_assignments(agent_id) WHERE ended_at IS NULL
    """)
    # A withdrawn permission breaks continuity even when restored before
    # the next lease check. Fence both identities if an override moves.
    for operation, refs in (("INSERT", ("NEW",)), ("DELETE", ("OLD",)), ("UPDATE", ("OLD", "NEW"))):
        changes = "".join(f"""
            UPDATE research_worker_identities SET revision=revision+1
            WHERE agent_id={ref}.agent_id AND {ref}.context='research'
              AND {ref}.tool_name='category:research';
        """ for ref in refs)
        conn.execute(f"""
            CREATE TRIGGER IF NOT EXISTS research_worker_override_{operation}
            AFTER {operation} ON agent_toolset_overrides BEGIN {changes} END
        """)
    for table in ("research_worker_assignments", "research_worker_bindings"):
        for action in ("DELETE", "UPDATE"):
            # Only a one-way close is allowed. Keep the original owner even
            # after the roster row disappears or the binding changes.
            condition = ""
            if table == "research_worker_assignments" and action == "UPDATE":
                columns = [r[1] for r in conn.execute(f"PRAGMA table_info({table})") if r[1] != "ended_at"]
                condition = "WHEN OLD.ended_at IS NOT NULL OR NEW.ended_at IS NULL OR " + " OR ".join(
                    f"OLD.{col} IS NOT NEW.{col}" for col in columns
                )
            conn.execute(f"""
                CREATE TRIGGER IF NOT EXISTS {table}_deny_{action} BEFORE {action} ON {table} {condition}
                BEGIN SELECT RAISE(ABORT, 'Research assignment history is immutable'); END
            """)


def install_grants(conn: sqlite3.Connection) -> None:
    # Each superseding record also identifies the authority it revokes.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_policy_versions (
            version INTEGER PRIMARY KEY CHECK(version>0),
            mode TEXT NOT NULL CHECK(mode IN ('directed','assisted','autonomous','stopped')),
            grant_id TEXT UNIQUE, grant_json TEXT, starts_at TEXT NOT NULL,
            system_digest TEXT NOT NULL, digest TEXT NOT NULL,
            revoked_grant_id TEXT UNIQUE REFERENCES research_policy_versions(grant_id), revoked_at TEXT,
            CHECK((grant_id IS NOT NULL)=(mode IN ('assisted','autonomous'))),
            CHECK((grant_json IS NULL)=(grant_id IS NULL)),
            CHECK((revoked_grant_id IS NULL)=(revoked_at IS NULL))
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_grant_usage (
            decision_id TEXT PRIMARY KEY NOT NULL,
            version INTEGER NOT NULL REFERENCES research_policy_versions(version),
            scope TEXT NOT NULL CHECK(scope IN ('paper_gap','queue_replay','synthetic','research','btc_overlap','btc_range_gap')),
            source_at TEXT NOT NULL, reserved_at TEXT NOT NULL,
            tokens INTEGER NOT NULL CHECK(tokens>=0), released_at TEXT
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_grant_version ON research_grant_usage(version)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_grant_active ON research_grant_usage(released_at)")
    for table in ("research_policy_versions", "research_grant_usage"):
        conn.execute(f"""
            CREATE TRIGGER IF NOT EXISTS {table}_keep_history BEFORE DELETE ON {table}
            BEGIN SELECT RAISE(ABORT,'Research grant history must be retained'); END
        """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS research_policy_immutable BEFORE UPDATE ON research_policy_versions
        BEGIN SELECT RAISE(ABORT,'Research policy is append-only'); END
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS research_grant_keep_usage BEFORE UPDATE ON research_grant_usage
        WHEN OLD.released_at IS NOT NULL OR NEW.released_at IS NULL OR NEW.decision_id<>OLD.decision_id
          OR NEW.version<>OLD.version OR NEW.scope<>OLD.scope OR NEW.source_at<>OLD.source_at
          OR NEW.reserved_at<>OLD.reserved_at OR NEW.tokens<>OLD.tokens
        BEGIN SELECT RAISE(ABORT,'Research grant usage may only be released once'); END
    """)


def install_planning(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_planning_calls (
            id TEXT PRIMARY KEY REFERENCES agent_call_reservations(id),
            decision_id TEXT NOT NULL, request_digest TEXT NOT NULL, policy_digest TEXT NOT NULL,
            policy_version INTEGER NOT NULL, grant_id TEXT NOT NULL, requested_at TEXT NOT NULL,
            worker_identity TEXT NOT NULL, worker_revision INTEGER NOT NULL, evidence_digest TEXT NOT NULL,
            attempt INTEGER NOT NULL CHECK(attempt BETWEEN 0 AND 8),
            route_id TEXT NOT NULL, route_revision TEXT NOT NULL, destination TEXT NOT NULL,
            price_version TEXT NOT NULL, max_tokens INTEGER NOT NULL CHECK(max_tokens>0),
            max_microusd INTEGER NOT NULL CHECK(max_microusd>0),
            state TEXT NOT NULL CHECK(state IN ('reserved','dispatched','held','settled','released','overrun')),
            reason TEXT, settled_tokens INTEGER, settled_microusd INTEGER, receipt_digest TEXT,
            UNIQUE(decision_id,attempt), UNIQUE(decision_id,route_id), UNIQUE(evidence_digest,attempt),
            CHECK((state IN ('settled','overrun'))=(receipt_digest IS NOT NULL)),
            CHECK((settled_tokens IS NOT NULL)=(receipt_digest IS NOT NULL)),
            CHECK((settled_microusd IS NOT NULL)=(receipt_digest IS NOT NULL))
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_planning_window ON research_planning_calls(requested_at)")
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS research_planning_preserve BEFORE DELETE ON research_planning_calls
        BEGIN SELECT RAISE(ABORT,'Retain planning history'); END
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS research_planning_identity
        BEFORE UPDATE OF id,decision_id,request_digest,policy_digest,policy_version,grant_id,requested_at,
            worker_identity,worker_revision,evidence_digest,attempt,route_id,route_revision,destination,price_version,
            max_tokens,max_microusd ON research_planning_calls
        BEGIN SELECT RAISE(ABORT,'Retain planning attribution'); END
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS research_planning_final BEFORE UPDATE ON research_planning_calls
        WHEN OLD.state IN ('released','settled','overrun')
        BEGIN SELECT RAISE(ABORT,'Retain planning receipt'); END
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_planning_disputes (
            call_id TEXT PRIMARY KEY NOT NULL REFERENCES research_planning_calls(id),
            detected_at TEXT NOT NULL, conflicting_digest TEXT
        )
    """)
    for operation in ("UPDATE", "DELETE"):
        conn.execute(f"""
            CREATE TRIGGER IF NOT EXISTS research_planning_dispute_keep_{operation}
            BEFORE {operation} ON research_planning_disputes
            BEGIN SELECT RAISE(ABORT,'Retain disputed planning receipts'); END
        """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS research_planning_dispute_keep_first
        BEFORE INSERT ON research_planning_disputes
        WHEN EXISTS (SELECT 1 FROM research_planning_disputes WHERE call_id=NEW.call_id)
        BEGIN SELECT RAISE(ABORT,'Retain the first planning dispute'); END
    """)
