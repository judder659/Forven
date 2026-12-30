"""One operator-authorized, packet-only task. Never a general agent queue item."""

from __future__ import annotations

import re
import sqlite3

from forven import brain
from forven.db import _insert_task_container, kv_read_scope
from forven.research_missions import policy
from forven.roster import REVIEW_TASK_TYPE, SKEPTIC_ID
from forven.system_mode_policy import task_source_is_claimable
from forven.system_pause import is_system_paused


def require_review_enabled(connection: sqlite3.Connection) -> None:
    """Recheck before assignment or dispatch inside the mission's short writer."""
    if not connection.in_transaction:
        raise ValueError("Experiment review requires the mission transaction.")
    with kv_read_scope(connection=connection):
        if not policy.phase2_enabled():
            raise ValueError("Experiment reviews require Phase 2 on an enabled paper profile.")
        if is_system_paused() or not task_source_is_claimable("user"):
            raise ValueError("The operator stopped work. Review the system controls.")
        if REVIEW_TASK_TYPE in brain._approval_required_task_types():
            raise ValueError("A review cannot bypass a required task approval.")
    # A valid custom slug cannot contain '@'. Refuse even a malformed import
    # rather than inheriting an ordinary worker account or its grants.
    if connection.execute("SELECT 1 FROM agents WHERE LOWER(TRIM(id))=?", (SKEPTIC_ID,)).fetchone():
        raise ValueError("An existing agent uses the Skeptic ID. Review its identity before starting a review.")


def assign_experiment_review(
    connection: sqlite3.Connection, *, mission_id: str, experiment_id: str, attempt_id: str, packet_digest: str,
) -> int:
    """Record the task in the same transaction as the review attempt and funding.

    The review service authenticates the packet, author, revision, budget and
    round. Neither a model nor an ordinary assignment can supply a prompt here.
    """
    require_review_enabled(connection)
    if (not all(isinstance(key, str) and re.fullmatch("[0-9a-f]{32}", key)
                for key in (mission_id, experiment_id, attempt_id))
            or not isinstance(packet_digest, str) or not re.fullmatch("[0-9a-f]{64}", packet_digest)):
        raise ValueError("Invalid experiment review references.")
    if not connection.execute(
        """SELECT 1 FROM research_missions m
           JOIN research_experiments e ON e.id=? AND e.mission_id<>m.id
           JOIN research_missions original ON original.id=e.mission_id AND original.owner=m.owner
           WHERE m.id=? AND m.owner='operator' AND m.origin='operator'
             AND m.state IN ('draft','proposed','active') AND m.deadline>?
             AND e.state='closed' AND e.report_json IS NOT NULL""",
        (experiment_id, mission_id, policy.now()),
    ).fetchone():
        raise ValueError("Review needs a closed experiment and a separate, unexpired operator mission.")
    task_id, _ = _insert_task_container(
        connection, SKEPTIC_ID, REVIEW_TASK_TYPE, "Review experiment evidence",
        "Check the frozen comparison against the supplied evidence in Missions.",
        {"origin_mode": "experiment_review", "mission_id": mission_id, "experiment_id": experiment_id,
         "attempt_id": attempt_id, "packet_digest": packet_digest},
        initial_status="mission_pending", source="user", deduplicate_title=False,
    )
    return task_id
