"""A separate operator decision can link one eligible local candidate to canonical validation."""

from __future__ import annotations

import json
import sqlite3

from forven.db import get_db, kv_read_scope
from forven.research_missions import (
    budgets, dispatch, experiments, ledger, lifecycle, lineage, policy, queries, receipts, references, repository as repo,
    review_sources,
)
from forven.research_missions.models import Blocked, Command, MissionError, OPERATOR
from forven.system_mode_policy import task_source_is_claimable
from forven.system_pause import is_system_paused


def _check(conn: sqlite3.Connection, mission: sqlite3.Row, command: Command) -> sqlite3.Row:
    policy.require_enabled()
    if mission["schema_version"] == 2 and not policy.phase2_enabled():
        raise MissionError("Phase 2 is disabled. The existing report remains available.", 503)
    experiment = repo.latest(conn, mission["id"])
    if (mission["version"] != command.expected_version or mission["state"] != "awaiting_decision"
            or not mission["strategy_id"] or mission["source"] != "local" or mission["deadline"] <= policy.now()
            or not experiment or experiment["state"] != "closed" or experiment["conclusion"] != "supported_in_scope"
            or not experiment["report_json"] or not experiment["consumed_at"]
            or experiment["scope_digest"] != repo.digest(repo.scope(mission))
            or experiments.plan_digest(json.loads(experiment["plan_json"])) != experiment["plan_digest"]
            or mission["rule_digest"] != experiments.rule_digest()
            or repo.current_attempt(conn, mission["id"])):
        raise MissionError("Refresh the result and review the authorized candidate.", current=queries.project(conn, mission))
    if is_system_paused() or not task_source_is_claimable("user"):
        raise Blocked("stopped", "Review the system controls before starting independent validation.")
    if lifecycle.check_trials(conn, experiment["id"]) != 4:
        raise Blocked("preview_unknown", "This comparison needs four verified measurements.")
    experiments.verify_policy(json.loads(experiment["plan_json"]))
    references.verify(conn, mission, json.loads(experiment["plan_json"]))
    dispatch.check_history(conn, mission["id"])
    ledger.check_receipts(conn, mission["id"])
    ledger.check_capacity(conn, mission)
    budgets.require_verified(conn, experiment)
    return experiment


def _accept(
    conn: sqlite3.Connection, mission: sqlite3.Row, experiment: sqlite3.Row, workflow: dict, gate: dict,
) -> None:
    from forven.research_missions import candidate

    sid = mission["strategy_id"]
    if (workflow["strategy_id"] != sid or workflow["status"] != "pending" or gate.get("ok") is not True
            or gate.get("stage") != "quick_screen" or gate.get("pending_approval") or gate.get("failed_gates")
            or conn.execute("SELECT 1 FROM research_handoffs WHERE strategy_id=? AND origin_task_key=?",
                            (sid, mission["candidate_task_key"])).fetchone()):
        raise Blocked("candidate_hold", "Review this candidate and its existing validation workflow.")
    origin = candidate.validate(conn, sid, mission["candidate_digest"], json.loads(experiment["plan_json"]))
    trials = lineage.trial_count(conn, mission, experiment)
    task = conn.execute("SELECT id,created_at FROM agent_tasks WHERE display_id=?", (origin,)).fetchone()
    attempt = conn.execute(
        "SELECT id FROM research_attempts WHERE experiment_id=? AND status='completed'", (experiment["id"],),
    ).fetchone()
    if not task or task["id"] != mission["candidate_task_key"] or not task["created_at"] or not attempt:
        raise Blocked("missing_task", "Both the original developer task and verified comparison are required.")
    now = policy.now()
    if mission["deadline"] <= now:
        raise Blocked("deadline", "The deadline elapsed before validation could be accepted.")
    for kind, ref in (("strategy", sid), ("workflow", workflow["id"])):
        repo.evidence(conn, experiment, attempt["id"], kind, ref, now)
    # Gate reports are projections. Keep a typed snapshot ID and the permitted status only.
    repo.evidence(conn, experiment, attempt["id"], "gate_report", sid, now, measurement={
        "stage": "quick_screen", "status": gate.get("status"), "strategy_id": sid,
    })
    report_id = conn.execute(
        "SELECT id FROM research_evidence WHERE experiment_id=? AND kind='gate_report' AND reference=?",
        (experiment["id"], sid),
    ).fetchone()[0]
    conn.execute(
        """INSERT INTO research_handoffs
           (mission_id,experiment_id,strategy_id,origin_task_id,origin_task_key,origin_task_created_at,
            workflow_id,report_id,accepted_at,preview_trials) VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (mission["id"], experiment["id"], sid, origin, task["id"], task["created_at"], workflow["id"], report_id, now, trials),
    )


def submit(mission_id: str, command: Command, digest: str) -> dict:
    """The canonical queue owns the only writer transaction. A lost response replays its receipt."""
    from forven.research_missions import candidate

    args = ("handoff", mission_id, command.command_id, digest)
    try:
        with get_db() as conn, kv_read_scope(connection=conn):
            conn.execute("BEGIN")
            mission = repo.public_mission(conn, mission_id)
            prior = receipts.replay(conn, *args)
            if prior is not None:
                return prior
            experiment = _check(conn, mission, command)
            plan = json.loads(experiment["plan_json"])
            source = review_sources.capture_local(conn, plan, experiment["plan_digest"])
        # Operator review can span a data replacement or a changed research cutoff.
        # Rebuild only the local input fingerprint, outside the queue writer.
        experiments.revalidate(plan, expected_digest=experiment["plan_digest"])

        def on_accept(conn: sqlite3.Connection, workflow: dict, gate: dict) -> None:
            with kv_read_scope(connection=conn):
                current = repo.get(conn, mission_id)
                if receipts.replay(conn, *args) is not None:
                    raise MissionError("This authorization was already accepted.")
                experiment = _check(conn, current, command)
                _accept(conn, current, experiment, workflow, gate)
                now = policy.now()
                repo.change(conn, current, "completed", "handoff", now, actor=OPERATOR,
                            reason="Accepted for separate validation. No gate outcome is implied.",
                            command_id=command.command_id, summary=current["summary"],
                            payload={"workflow_id": workflow["id"], "operator_reason": command.reason})
                receipts.record(conn, *args, mission_id, command.expected_version, now)
                # This callback still owns the queue writer. A changed source
                # must roll back its workflow, evidence and operator receipt together.
                source.require(conn, experiment)

        candidate.submit(mission["strategy_id"], on_accept=on_accept)
    except Blocked as exc:
        error = str(exc)
    except MissionError as exc:
        if exc.status != 409:
            raise
        error = str(exc)
    except Exception:
        # A failure to refresh the canonical gate report can happen *after*
        # commit. Only trust a durable receipt, never automatically resubmit.
        error = "Validation acceptance could not be verified. Inspect the candidate before deciding again."
    else:
        error = "The canonical queue did not accept this candidate. Review its current gate report."
    with get_db() as conn:
        conn.execute("BEGIN")
        current = repo.get(conn, mission_id)
        prior = receipts.replay(conn, *args)
        if prior is not None:
            return prior
        raise MissionError(error, current=queries.project(conn, current))
