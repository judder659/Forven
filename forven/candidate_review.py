"""Read-only checks for promoting or retiring a research candidate.

A background scan is advisory. The lifecycle writer verifies the same
candidate and its outstanding work again before committing any cleanup.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any

from forven.gauntlet.queries import CANDIDATE_SQL, NO_APPROVAL_SQL
from forven.transition_evidence import VALIDATION_PENDING_STATUSES, VISIBLE_EVIDENCE_SQL
from forven.util import normalize_stage

_REVIEW_FIELDS = (
    "id", "owner", "stage", "status", "stage_changed_at", "type", "runtime_type",
    "params", "symbol", "timeframe", "metrics", "origin_task_id",
)
REVIEW_COLUMNS = ", ".join(f"s.{key}" for key in _REVIEW_FIELDS)


def review(row: sqlite3.Row, *, idle_since: str | None = None, no_history: bool = False) -> dict[str, Any]:
    """Bind a cleanup decision without putting raw parameters in the event log."""
    values = [row[key] for key in _REVIEW_FIELDS]
    digest = hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()
    return {"digest": digest, "idle_since": idle_since, "no_history": no_history}


def owns_verdict(workflow: dict[str, Any] | None) -> bool:
    """Leave active work and actual failed steps to the Gauntlet demotion sweep."""
    if not workflow or workflow["status"] in {"cancelled", "passed"}:
        return False
    # Some legacy workflows have a failed header but no failed step. Only
    # a measured, independently reviewed decision can retire one of these.
    return workflow["status"] != "failed_gate" or bool(workflow.get("blocking_step_key"))


def fallback_promotion_token(conn: sqlite3.Connection, sid: str, stage: str) -> str | None:
    """Bind the fallback tester to the same candidate and workflow at commit.

    Rows with no workflow can predate the store. A cancelled, failed or
    in-flight workflow owns the next action, including during Quick Screen.
    A prior pass must belong to the current stay in the Gauntlet.
    """
    from forven.pipeline_activity import current_workflows

    row = conn.execute(
        f"""SELECT {REVIEW_COLUMNS} FROM strategies s WHERE s.id=? AND {CANDIDATE_SQL}
            AND {NO_APPROVAL_SQL}
            AND NOT EXISTS (SELECT 1 FROM agent_tasks t WHERE t.display_id=s.origin_task_id
                AND t.type='generate_strategies' AND CASE WHEN json_valid(t.input_data)
                THEN json_extract(t.input_data,'$.origin_mode')='autonomous_creation' END)""",
        (sid,),
    ).fetchone()
    if row is None or normalize_stage(row["stage"] or row["status"]) != stage:
        return None
    workflow = current_workflows(conn, [sid]).get(sid)
    digest = review(row)["digest"]
    if not workflow:
        return digest
    if workflow["status"] != "passed" or stage != "gauntlet":
        return None
    passed = conn.execute(
        """SELECT id, status, completed_at, julianday(COALESCE(NULLIF(completed_at,''),created_at))
                  >= julianday(COALESCE(NULLIF(?,''),'1970-01-01')) AS current_stay
           FROM gauntlet_workflows WHERE id=?""",
        (row["stage_changed_at"], workflow["workflow_id"]),
    ).fetchone()
    if not passed or passed["status"] != "passed" or not passed["current_stay"]:
        return None
    return f"{digest}:{passed['id']}:{passed['completed_at']}"


def still_unclaimed(conn: sqlite3.Connection, row: sqlite3.Row, token: dict[str, Any]) -> bool:
    """Check under the lifecycle write lock, without opening another connection."""
    from forven.pipeline_activity import current_workflows, pending_strategy_approval

    if not isinstance(token, dict) or token.get("digest") != review(row)["digest"]:
        return False
    sid = row["id"]
    if (row["stage"] not in {"quick_screen", "gauntlet"} or not conn.execute(
        f"SELECT 1 FROM strategies s WHERE s.id=? AND {CANDIDATE_SQL}", (sid,),
    ).fetchone()):
        return False
    workflow = current_workflows(conn, [sid], details=True).get(sid)
    if owns_verdict(workflow):
        return False
    if not workflow and row["origin_task_id"] and conn.execute(
        """SELECT 1 FROM agent_tasks WHERE display_id=? AND type='generate_strategies'
           AND CASE WHEN json_valid(input_data) THEN json_extract(input_data,'$.origin_mode')='autonomous_creation' END""",
        (row["origin_task_id"],),
    ).fetchone():
        return False  # Registration can predate the bounded workflow backfill.
    if conn.execute(
        """SELECT 1 FROM trades WHERE UPPER(status)='OPEN'
           AND (strategy_id=? OR (COALESCE(strategy_id,'')='' AND strategy=?)) LIMIT 1""", (sid, sid),
    ).fetchone():
        return False
    if pending_strategy_approval(conn, sid):
        return False
    if conn.execute(
        """SELECT 1 FROM agent_tasks WHERE strategy_id=?
           AND status IN ('pending','queued','running','in_progress','paused_manual') LIMIT 1""", (sid,),
    ).fetchone():
        return False
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='paper_queue'").fetchone():
        from forven.paper_pool import _stale_cutoff

        if conn.execute(
            "SELECT 1 FROM paper_queue WHERE strategy_id=? AND julianday(updated_at)>=julianday(?)",
            (sid, _stale_cutoff()),
        ).fetchone():
            return False
    condition = [f"br.strategy_id=? AND {VISIBLE_EVIDENCE_SQL}"]
    values: list[Any] = [sid]
    if not token.get("no_history"):
        # A completed job can arrive between the idle scan and the writer.
        marks = ",".join("?" for _ in VALIDATION_PENDING_STATUSES)
        busy = [
            f"CASE WHEN json_valid(br.{col}) THEN LOWER(TRIM(json_extract(br.{col},'$.status'))) IN ({marks}) END"
            for col in ("metrics_json", "config_json")
        ]
        values.extend(list(VALIDATION_PENDING_STATUSES) * 2)
        if cutoff := token.get("idle_since"):
            if conn.execute(
                """SELECT 1 FROM strategy_events WHERE strategy_id=? AND julianday(created_at)>=julianday(?)
                   UNION ALL SELECT 1 FROM agent_tasks WHERE strategy_id=?
                     AND julianday(COALESCE(completed_at, started_at, created_at))>=julianday(?) LIMIT 1""",
                (sid, cutoff, sid, cutoff),
            ).fetchone():
                return False
            busy.append("julianday(br.created_at)>=julianday(?)")
            values.append(cutoff)
        condition.append("(" + " OR ".join(busy) + ")")
    return not conn.execute(
        f"SELECT 1 FROM backtest_results br WHERE {' AND '.join(condition)} LIMIT 1", values,
    ).fetchone()
