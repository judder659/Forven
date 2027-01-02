"""Additive mission storage. Never rewrite the task, provider or research history."""

import sqlite3

from forven.research_missions.coordination_schema import install_initiator


def install_schema(conn: sqlite3.Connection) -> None:
    # Execute separately. executescript commits any surrounding migration transaction.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_missions (
            sequence INTEGER PRIMARY KEY AUTOINCREMENT,
            id TEXT NOT NULL UNIQUE,
            objective TEXT NOT NULL,
            origin TEXT NOT NULL CHECK(origin='operator'),
            owner TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('draft','proposed','active','paused','blocked',
                                                'awaiting_decision','completed','cancelled','expired','failed')),
            version INTEGER NOT NULL CHECK(version > 0),
            market TEXT NOT NULL,
            timeframe TEXT NOT NULL,
            source TEXT NOT NULL CHECK(source IN ('synthetic','local')),
            rule_digest TEXT NOT NULL,
            strategy_id TEXT, candidate_digest TEXT, candidate_task_key INTEGER,
            max_experiments INTEGER NOT NULL CHECK(max_experiments > 0),
            max_tokens INTEGER NOT NULL CHECK(max_tokens >= 0),
            max_cost_microusd INTEGER NOT NULL CHECK(max_cost_microusd >= 0),
            deadline TEXT NOT NULL,
            reason TEXT, stop_reason TEXT, summary TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            CHECK((strategy_id IS NULL AND candidate_digest IS NULL AND candidate_task_key IS NULL) OR
                  (strategy_id IS NOT NULL AND candidate_digest IS NOT NULL AND candidate_task_key IS NOT NULL
                   AND source='local'))
        )
    """)
    install_initiator(conn)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_mission_deadline ON research_missions(state,deadline)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_mission_history ON research_missions(owner,state,sequence)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_mission_candidate ON research_missions(strategy_id,candidate_task_key)")
    # A hypothesis here is a private claim. Do not promote it into the public idea pool.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_experiments (
            id TEXT PRIMARY KEY NOT NULL,
            mission_id TEXT NOT NULL REFERENCES research_missions(id),
            hypothesis_id TEXT NOT NULL UNIQUE,
            revision INTEGER NOT NULL CHECK(revision > 0),
            parent_id TEXT REFERENCES research_experiments(id),
            claim TEXT NOT NULL, control TEXT NOT NULL, minimum_trades INTEGER NOT NULL,
            scope_json TEXT NOT NULL, scope_digest TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('planned','declared','running','review','closed','blocked','cancelled')),
            authored_at TEXT NOT NULL,
            plan_json TEXT, plan_digest TEXT, cutoff TEXT, frozen_at TEXT, consumed_at TEXT,
            conclusion TEXT CHECK(conclusion IN ('supported_in_scope','contradicted','inconclusive','untested')),
            reason TEXT, report_json TEXT,
            UNIQUE(mission_id,revision), UNIQUE(mission_id,id),
            CHECK((plan_json IS NULL AND plan_digest IS NULL AND frozen_at IS NULL) OR
                  (plan_json IS NOT NULL AND plan_digest IS NOT NULL AND frozen_at IS NOT NULL)),
            CHECK(consumed_at IS NULL OR plan_digest IS NOT NULL)
        )
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS research_declaration_immutable
        BEFORE UPDATE ON research_experiments
        WHEN NEW.id IS NOT OLD.id OR NEW.scope_json IS NOT OLD.scope_json OR NEW.scope_digest IS NOT OLD.scope_digest
          OR NEW.revision IS NOT OLD.revision OR NEW.parent_id IS NOT OLD.parent_id
          OR NEW.claim IS NOT OLD.claim OR NEW.control IS NOT OLD.control OR NEW.minimum_trades IS NOT OLD.minimum_trades
          OR NEW.mission_id IS NOT OLD.mission_id OR NEW.hypothesis_id IS NOT OLD.hypothesis_id
          OR NEW.authored_at IS NOT OLD.authored_at
          OR (OLD.frozen_at IS NOT NULL AND (NEW.frozen_at IS NOT OLD.frozen_at OR NEW.cutoff IS NOT OLD.cutoff
              OR NEW.plan_digest IS NOT OLD.plan_digest OR NEW.plan_json IS NOT OLD.plan_json))
          OR (OLD.consumed_at IS NOT NULL AND NEW.consumed_at IS NOT OLD.consumed_at)
          OR (OLD.report_json IS NOT NULL AND (NEW.report_json IS NOT OLD.report_json
              OR NEW.conclusion IS NOT OLD.conclusion))
        BEGIN SELECT RAISE(ABORT,'Create a new revision to change a declared experiment'); END
    """)
    # Keep the historical task ID even when a user prunes an ordinary task list.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_attempts (
            id TEXT PRIMARY KEY NOT NULL,
            mission_id TEXT NOT NULL REFERENCES research_missions(id),
            experiment_id TEXT,
            step TEXT NOT NULL, attempt_number INTEGER NOT NULL CHECK(attempt_number > 0),
            dispatch_key TEXT NOT NULL UNIQUE, task_id INTEGER NOT NULL UNIQUE,
            task_display_id TEXT NOT NULL, role TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('queued','running','stopping','paused','blocked',
                                                  'completed','cancelled','interrupted','failed')),
            failure_class TEXT, lease TEXT, lease_until TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL, started_at TEXT, ended_at TEXT,
            FOREIGN KEY(mission_id,experiment_id) REFERENCES research_experiments(mission_id,id),
            UNIQUE(mission_id,experiment_id,step,attempt_number),
            UNIQUE(mission_id,task_id)
        )
    """)
    conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_mission_owner ON research_attempts(mission_id)
        WHERE status IN ('queued','running','stopping','paused')
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_mission_display ON research_attempts(task_display_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_mission_dispatch ON research_attempts(status,lease_until,created_at)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_evidence (
            id TEXT PRIMARY KEY NOT NULL,
            mission_id TEXT NOT NULL, experiment_id TEXT NOT NULL, attempt_id TEXT REFERENCES research_attempts(id),
            kind TEXT NOT NULL, reference TEXT NOT NULL, scope_digest TEXT NOT NULL,
            as_of TEXT NOT NULL, visibility TEXT NOT NULL CHECK(visibility='operator'),
            missing_reason TEXT, measurement_json TEXT,
            FOREIGN KEY(mission_id,experiment_id) REFERENCES research_experiments(mission_id,id),
            UNIQUE(experiment_id,kind,reference)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_reservations (
            id TEXT PRIMARY KEY NOT NULL REFERENCES agent_call_reservations(id),
            mission_id TEXT NOT NULL, task_id INTEGER NOT NULL, call_key TEXT NOT NULL,
            route TEXT NOT NULL, price_basis TEXT NOT NULL, request_digest TEXT NOT NULL,
            max_tokens INTEGER NOT NULL CHECK(max_tokens>=0),
            max_cost_microusd INTEGER NOT NULL CHECK(max_cost_microusd>=0),
            settled_tokens INTEGER CHECK(settled_tokens>=0),
            settled_microusd INTEGER CHECK(settled_microusd>=0),
            state TEXT NOT NULL CHECK(state IN ('reserved','dispatched','held','released','settled','overrun','conflict')),
            reason TEXT, provenance TEXT, receipt_digest TEXT, provider_receipt_json TEXT,
            requested_at TEXT NOT NULL, dispatched_at TEXT, settled_at TEXT,
            FOREIGN KEY(mission_id,task_id) REFERENCES research_attempts(mission_id,task_id)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_research_call_task ON research_reservations(task_id,state)")
    conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_mission_reservation_key ON research_reservations(mission_id,call_key)
        WHERE state<>'released'
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS research_reservation_immutable
        BEFORE UPDATE ON research_reservations
        WHEN NEW.id IS NOT OLD.id OR NEW.mission_id IS NOT OLD.mission_id OR NEW.task_id IS NOT OLD.task_id
          OR NEW.call_key IS NOT OLD.call_key OR NEW.route IS NOT OLD.route OR NEW.price_basis IS NOT OLD.price_basis
          OR NEW.request_digest IS NOT OLD.request_digest OR NEW.max_tokens IS NOT OLD.max_tokens
          OR NEW.max_cost_microusd IS NOT OLD.max_cost_microusd OR NEW.requested_at IS NOT OLD.requested_at
          OR (OLD.provider_receipt_json IS NOT NULL AND NEW.provider_receipt_json IS NOT OLD.provider_receipt_json)
          OR (OLD.settled_at IS NOT NULL AND (NEW.settled_at IS NOT OLD.settled_at
              OR NEW.receipt_digest IS NOT OLD.receipt_digest OR NEW.settled_tokens IS NOT OLD.settled_tokens
              OR NEW.settled_microusd IS NOT OLD.settled_microusd OR NEW.provenance IS NOT OLD.provenance))
        BEGIN SELECT RAISE(ABORT,'A mission reservation and its receipt are immutable'); END
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_events (
            sequence INTEGER PRIMARY KEY AUTOINCREMENT, mission_id TEXT NOT NULL REFERENCES research_missions(id),
            actor TEXT NOT NULL, action TEXT NOT NULL, command_id TEXT, version INTEGER NOT NULL,
            from_state TEXT, to_state TEXT NOT NULL, reason TEXT,
            payload_json TEXT NOT NULL CHECK(length(payload_json)<=4096), created_at TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_mission_events ON research_events(mission_id,sequence)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_commands (
            actor TEXT NOT NULL, operation TEXT NOT NULL, target TEXT NOT NULL, command_id TEXT NOT NULL,
            mission_id TEXT NOT NULL REFERENCES research_missions(id), request_digest TEXT NOT NULL,
            expected_version INTEGER NOT NULL, response_json TEXT NOT NULL, created_at TEXT NOT NULL,
            PRIMARY KEY(actor,operation,target,command_id)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_mission_commands ON research_commands(mission_id,created_at)")
    # The link outlives task pruning. A deleted or reused display ID alone must
    # never transfer a comparison's cutoff or trial count to an unrelated task.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS research_handoffs (
            mission_id TEXT PRIMARY KEY NOT NULL, experiment_id TEXT NOT NULL UNIQUE,
            strategy_id TEXT NOT NULL, origin_task_id TEXT NOT NULL,
            origin_task_key INTEGER NOT NULL, origin_task_created_at TEXT NOT NULL,
            workflow_id TEXT NOT NULL UNIQUE, report_id TEXT NOT NULL UNIQUE REFERENCES research_evidence(id),
            accepted_at TEXT NOT NULL, preview_trials INTEGER NOT NULL CHECK(preview_trials>=2),
            UNIQUE(strategy_id,origin_task_key,origin_task_created_at),
            FOREIGN KEY(mission_id,experiment_id) REFERENCES research_experiments(mission_id,id)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_mission_origin ON research_handoffs(origin_task_id)")
    for table in ("research_events", "research_commands", "research_evidence", "research_handoffs"):
        for operation in ("UPDATE", "DELETE"):
            conn.execute(f"""
                CREATE TRIGGER IF NOT EXISTS {table}_deny_{operation} BEFORE {operation} ON {table}
                BEGIN SELECT RAISE(ABORT,'Mission history is append-only'); END
            """)
