"""Fast, read-only pipeline inventory independent of cached gate evaluations."""

from collections import Counter
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import datetime, timezone
import json
import sqlite3
from typing import Any

from forven.probation_rules import IN_PROBATION, NO_NEW_ENTRIES
from forven.util import normalize_stage

ACTIVE_STAGES = ("quick_screen", "gauntlet", "paper", "live_graduated")
PRE_PAPER = {"quick_screen", "gauntlet"}
# Keep historical and manual-backtest rows out of the candidate list. In
# particular normalize_stage maps unrecognised labels to quick_screen.
REFERENCE_STAGES = ("prebuilt", "template", "reference", "catalog")
_EXCLUDED = (
    "archived", "retired", "trash", "killed", "deprecated", "rejected", "failed",
    "backtest_failed", "backtest-failed", "backtestfailed", "research_only",
    "research-only", "researchonly", *REFERENCE_STAGES,
)
STRATEGY_COLUMNS = (
    "id, display_id, name, display_name, type, symbol, timeframe, stage, status, "
    "status_reason, demotion_count, stage_changed_at, created_at, updated_at, owner"
)
_PROBATION_STATE = "(SELECT state FROM strategy_probation WHERE strategy_id = strategies.id) AS probation_state"
# Three ordinary scheduler ticks. A missing, stalled or malformed heartbeat
# is not evidence of an idle worker pool.
_MAX_SAMPLE_AGE_SECONDS = 90
_ConnectionFactory = Callable[[], AbstractContextManager[sqlite3.Connection]]


def pool_probation_badge(state: str, label: tuple[str, str | None] | None) -> dict[str, Any] | None:
    """Only a current trial or an explicit pause/demotion belongs in the pool's probation list."""
    if state not in NO_NEW_ENTRIES and (not label or label[0] != "first_live_check"):
        return None
    return {"state": state, "size_pct": float(label[1]) if label and label[1] else None}


def active_rows(
    conn: sqlite3.Connection, *, details: bool = False, newest_first: bool = False,
) -> list[dict[str, Any]]:
    """Resolve probation once for counts and filters, before any card limit."""
    columns = STRATEGY_COLUMNS if details else "id, stage, status, owner"
    order = "ORDER BY datetime(COALESCE(stage_changed_at, updated_at, created_at)), id" if details else ""
    if newest_first:
        order = "ORDER BY updated_at DESC, id"
    rows = conn.execute(
        f"""SELECT {columns}, {_PROBATION_STATE} FROM strategies
            WHERE LOWER(COALESCE(NULLIF(TRIM(stage), ''), TRIM(status), ''))
                NOT IN ({','.join('?' for _ in _EXCLUDED)})
            {order}""",
        _EXCLUDED,
    )
    rows = list(rows)
    from forven import shared_pool
    from forven.portfolio import pool_access

    live_candidates = {str(r["id"]) for r in rows if r["probation_state"] in IN_PROBATION}
    pool_on = bool(live_candidates) and shared_pool.pool_active(pool_access.kv(conn, "forven:settings"))
    pool_labels: dict[str, tuple[str, str | None]] = {}
    if pool_on:
        pool_labels = pool_access.reporting_stages(conn, live_candidates) or {}
    result = []
    for raw in rows:
        row = dict(raw)
        stage = normalize_stage(str(row["stage"] or "").strip() or row["status"])
        if stage not in ACTIVE_STAGES or (stage in PRE_PAPER and str(row["owner"] or "").strip().lower() == "system"):
            continue
        row["stage"] = stage
        in_probation = stage == "live_graduated" and row["probation_state"] in IN_PROBATION
        if in_probation and pool_on:
            label = pool_labels.get(str(row["id"]))
            in_probation = pool_probation_badge(row["probation_state"], label) is not None
        row["pipeline_stage"] = "probation" if in_probation else stage
        result.append(row)
    return result


def active_strategy_preview(connect: _ConnectionFactory) -> tuple[int, list[dict[str, Any]]]:
    """Read only the displayed fields for recent candidates, keeping the full count."""
    with connect() as conn:
        conn.execute("BEGIN")
        rows = active_rows(conn, newest_first=True)
        visible = rows[:150]
        if not visible:
            return len(rows), []
        ids = [row["id"] for row in visible]
        # Avoid fetching archived sources, parameter grids and results into a
        # prompt. CASE protects older profiles with empty or partial metrics.
        details = conn.execute(
            f"""SELECT id, COALESCE(NULLIF(display_name, ''), name) AS name, symbol, timeframe,
                       CASE WHEN json_valid(metrics) THEN json_extract(metrics, '$.fitness_score') END AS fitness,
                       CASE WHEN json_valid(metrics) THEN COALESCE(json_extract(metrics, '$.sharpe_ratio'),
                                                                  json_extract(metrics, '$.sharpe')) END AS sharpe
                FROM strategies WHERE id IN ({','.join('?' for _ in ids)})""",
            ids,
        )
        by_id = {row["id"]: dict(row) for row in details}
        return len(rows), [
            {**by_id[row["id"]], "pipeline_stage": row["pipeline_stage"]}
            for row in visible if row["id"] in by_id
        ]


def pending_strategy_approval(conn: sqlite3.Connection, strategy_id: str) -> dict[str, Any] | None:
    """Read the same operator decision for cards and transactional promotion checks."""
    row = conn.execute(
        """SELECT id, approval_type, requested_status, reason, created_at AS at FROM approvals
           WHERE target_type = 'strategy' AND target_id = ? AND status IN ('pending_approval','pending')
           ORDER BY datetime(created_at) DESC, id DESC LIMIT 1""",
        (strategy_id,),
    ).fetchone()
    return dict(row) if row else None


def current_workflows(
    conn: sqlite3.Connection, strategy_ids: list[str], *, details: bool = False,
) -> dict[str, dict[str, Any]]:
    """Latest definition only. Do not materialize result artifacts or obsolete runs."""
    if not strategy_ids:
        return {}
    from forven.gauntlet.queries import FINISHED_RESULT_SQL

    # Error payloads can contain a full outcome. The queue inventory only needs
    # status and the matching job ID test used by the scheduler itself.
    error = join = ""
    if details:
        # current_step_key is the first unfinished job. Re-arming an earlier
        # validation moves it ahead of the blocked promotion gate. Keep the
        # actual job and read the first matching blocker by indexed step order.
        error = ", s.step_key AS blocking_step_key, COALESCE(s.error_json, w.error_json) AS error_json"
        join = """
            LEFT JOIN gauntlet_steps s ON s.rowid = CASE
                WHEN w.status IN ('blocked_operator','blocked_data','blocked_runtime','failed_gate','cancelled')
                THEN (SELECT b.rowid FROM gauntlet_steps b
                      WHERE b.workflow_id = w.id AND b.status = w.status ORDER BY b.order_index LIMIT 1)
            END
        """
    result = {}
    try:
        for start in range(0, len(strategy_ids), 400):
            chunk = strategy_ids[start:start + 400]
            rows = conn.execute(
                f"""SELECT w.id AS workflow_id, w.strategy_id, w.status, w.current_step_key,
                           CASE WHEN w.status = 'running' THEN {FINISHED_RESULT_SQL} ELSE 0 END AS collecting
                           {error}
                    FROM gauntlet_workflows w {join}
                    WHERE w.strategy_id IN ({','.join('?' for _ in chunk)})
                    AND w.definition_version = (SELECT MAX(latest.definition_version) FROM gauntlet_workflows latest
                                                WHERE latest.strategy_id = w.strategy_id)""",
                chunk,
            )
            result.update((row["strategy_id"], dict(row)) for row in rows)
    except sqlite3.OperationalError as exc:
        if "no such table: gauntlet_workflows" in str(exc):
            return {}  # The first workflow creates the schema.
        raise
    return result


def _worker_observation(conn: sqlite3.Connection, now: datetime) -> dict[str, Any]:
    row = conn.execute("SELECT value FROM kv WHERE key = 'scheduler:gauntlet_workers'").fetchone()
    try:
        sample = json.loads(row[0]) if row is not None else None
    except (TypeError, ValueError, RecursionError):
        return {"state": "unavailable", "active": None, "checked_at": None}
    if not isinstance(sample, dict):
        return {"state": "missing", "active": None, "checked_at": None}
    checked_at = sample.get("checked_at")
    active = sample.get("active")
    try:
        timestamp = datetime.fromisoformat(str(checked_at).replace("Z", "+00:00"))
        age = (now - timestamp).total_seconds()
    except (TypeError, ValueError, OverflowError):
        return {"state": "unavailable", "active": None, "checked_at": None}
    if age > _MAX_SAMPLE_AGE_SECONDS:
        return {"state": "stale", "active": None, "checked_at": checked_at}
    if age < 0 or type(active) is not int or active < 0:
        return {"state": "unavailable", "active": None, "checked_at": checked_at}
    return {"state": "recent", "active": active, "checked_at": checked_at}


def pipeline_activity(connect: _ConnectionFactory) -> dict[str, Any]:
    """Read candidates, work and the scheduler sample from the same SQLite snapshot."""
    with connect() as conn:
        conn.execute("BEGIN")
        rows = active_rows(conn)
        pre_paper = {row["id"]: row["stage"] for row in rows if row["stage"] in PRE_PAPER}
        workflows = current_workflows(conn, list(pre_paper))
        now = datetime.now(timezone.utc)
        workers = _worker_observation(conn, now)
    counts = dict.fromkeys(("queued", "running", "collecting", "blocked", "unassigned"), 0)
    waits: Counter[tuple[str, str | None, str]] = Counter()
    for sid, stage in pre_paper.items():
        workflow = workflows.get(sid, {})
        status = workflow.get("status")
        if status == "running":
            counts["collecting" if workflow["collecting"] else "running"] += 1
        elif status == "pending" or str(status).startswith("blocked_"):
            bucket = "queued" if status == "pending" else "blocked"
            counts[bucket] += 1
            waits[(stage, workflow["current_step_key"], bucket)] += 1
        else:
            # Missing or terminal workflow, e.g. cancelled. Not in the drain queue.
            counts["unassigned"] += 1
    largest_wait = None
    if waits:
        (stage, step, bucket), count = waits.most_common(1)[0]
        largest_wait = {"stage": stage, "step": step, "status": bucket, "count": count}
    return {
        "ok": True, "generated_at": now.isoformat(),
        "by_pipeline_stage": dict(Counter(row["pipeline_stage"] for row in rows)),
        "workflows": counts, "largest_wait": largest_wait, "workers": workers,
    }
