"""Short-lived execution rights. A task ID alone never grants a comparison."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import json
import sqlite3

from forven.db import kv_read_scope
from forven.research_missions import declarations, dispatch, experiments, ledger, lineage, policy, references, repository as repo
from forven.research_missions.models import Blocked

LEASE_SECONDS = 180


class LostLease(Exception):
    """A different worker, a stop or a changed declaration owns the next step."""


@dataclass(frozen=True)
class Lease:
    mission_id: str
    experiment_id: str
    attempt_id: str
    task_id: int
    version: int
    token: str
    deadline: str


def expires(timestamp: str) -> str:
    return (datetime.fromisoformat(timestamp) + timedelta(seconds=LEASE_SECONDS)).isoformat(timespec="microseconds")


def owner(conn: sqlite3.Connection, lease: Lease, timestamp: str) -> sqlite3.Row:
    row = repo.current_attempt(conn, lease.mission_id)
    if (not row or row["id"] != lease.attempt_id or row["task_id"] != lease.task_id
            or row["experiment_id"] != lease.experiment_id or row["lease"] != lease.token
            or row["status"] not in {"running", "stopping"} or not row["lease_until"]
            or row["lease_until"] <= timestamp):
        raise LostLease
    return row


def validate_scope(
    conn: sqlite3.Connection, mission: sqlite3.Row, experiment: sqlite3.Row, *, declared: bool = False,
) -> None:
    scope = repo.scope(mission)
    if mission["schema_version"] == 2 and not policy.phase2_enabled():
        raise Blocked("disabled", "Phase 2 is disabled. Review the profile before resuming.")
    engine = declarations.engine(mission)
    if (experiment["mission_id"] != mission["id"] or repo.digest(scope) != experiment["scope_digest"]
            or experiment["scope_json"] != repo.encode(scope) or scope["rule_digest"] != engine.rule_digest()):
        raise Blocked("scope_changed", "The authorized question or comparison code changed. Review the scope.")
    if experiment["state"] in {"closed", "cancelled"} or experiment["report_json"]:
        raise Blocked("closed", "This comparison already ended. Use a new revision.")
    if mission["strategy_id"]:
        from forven.research_missions import candidate

        if not experiment["plan_json"] and candidate.resolve(conn, mission["strategy_id"]) != mission["candidate_digest"]:
            raise Blocked("candidate_changed", "The original developer registration changed.")
    if not experiment["plan_json"]:
        if declared:
            raise Blocked("undeclared", "A frozen declaration is required before execution.")
        return
    try:
        plan = json.loads(experiment["plan_json"])
        references.verify(conn, mission, plan)
        if (experiments.plan_digest(plan) == experiment["plan_digest"]
                and declarations.matches(mission, plan)
                and plan["cutoff"] == experiment["cutoff"] and plan["as_of"] == experiment["authored_at"]
                and plan["prior_evidence_ids"] == lineage.prior_ids(conn, mission, experiment)):
            with kv_read_scope(connection=conn):
                engine.verify_policy(plan)
                if mission["strategy_id"]:
                    candidate.validate(conn, mission["strategy_id"], mission["candidate_digest"], plan)
            return
    except (ValueError, KeyError, TypeError):
        pass
    raise Blocked("scope_changed", "The comparison declaration no longer matches the authorized scope.")


def _settling_pair(
    conn: sqlite3.Connection, lease: Lease, mission: sqlite3.Row, attempt: sqlite3.Row,
) -> bool:
    """Only an ordinary pause lets an already started, isolated pair finish its rollback."""
    if (mission["subject"] != "setting" or mission["state"] != "paused" or attempt["status"] != "stopping"
            or mission["version"] != lease.version + 1 or not conn.execute(
                """SELECT 1 FROM research_events WHERE mission_id=? AND version=? AND actor='operator'
                   AND action='pause'""", (mission["id"], mission["version"]),
            ).fetchone()):
        return False
    counts = conn.execute(
        """SELECT COUNT(*) FILTER(WHERE kind='preview_started'),COUNT(*) FILTER(WHERE kind='preview')
           FROM research_evidence WHERE experiment_id=? AND attempt_id=?""",
        (lease.experiment_id, lease.attempt_id),
    ).fetchone()
    return counts[0] == counts[1] + 1


def check(
    conn: sqlite3.Connection, lease: Lease, timestamp: str, *, declared: bool = True,
    reservation_id: str | None = None, completing_pair: bool = False,
) -> tuple[sqlite3.Row, sqlite3.Row]:
    """Fence each new effect and publication under the same writer as its record."""
    attempt = owner(conn, lease, timestamp)
    mission = repo.get(conn, lease.mission_id)
    active = (attempt["status"] == "running" and mission["version"] == lease.version and mission["state"] == "active")
    if (mission["deadline"] != lease.deadline
            or not (active or completing_pair and _settling_pair(conn, lease, mission, attempt))):
        raise LostLease
    if mission["deadline"] <= timestamp:
        raise Blocked("deadline", "The absolute mission deadline elapsed.")
    if mission["initiator"] != "operator" and mission["subject"] == "strategy":
        from forven.research_missions.shadow_readiness import _credential_store_present
        if _credential_store_present(conn):
            raise Blocked("credential_store", "This offline exercise requires a profile without credential records.")
    experiment = repo.latest(conn, lease.mission_id)
    if not experiment or experiment["id"] != lease.experiment_id:
        raise Blocked("scope_changed", "The comparison revision has changed.")
    validate_scope(conn, mission, experiment, declared=declared)
    ledger.check_capacity(conn, mission, experiments=int(not experiment["consumed_at"]))
    ledger.check_receipts(conn, lease.mission_id)
    dispatch.check_history(conn, lease.mission_id, reservation_id=reservation_id)
    dispatch.require_active(conn, lease.task_id, reservation_id=reservation_id)
    conn.execute(
        "UPDATE research_attempts SET lease_until=?,updated_at=? WHERE id=?",
        (expires(timestamp), timestamp, lease.attempt_id),
    )
    return mission, experiment
