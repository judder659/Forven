"""Operator projections from a single read snapshot, with no queue effects."""

from __future__ import annotations

import json
import sqlite3

from forven.db import get_db
from forven.research_missions import ledger, policy, portfolio, repository as repo
from forven.research_missions.models import Blocked, MissionError, OPERATOR, State, TERMINAL

LIMIT_FIELDS = ("max_experiments", "max_tokens", "max_cost_microusd", "deadline")


def capability() -> dict:
    from forven.research_missions import experiments

    try:
        rule = experiments.rule_digest()
    except Blocked:
        # History stays available when the comparison engine cannot be verified.
        rule = ""
    result = {
        "market": "BTC/USDT", "timeframe": "4h", "sources": ["synthetic", "local"],
        "rule_digest": rule, "claim": experiments.CLAIM, "control": experiments.CONTROL,
        "minimum_trades": experiments.MINIMUM_TRADES, "description": experiments.RULE_DESCRIPTION,
        "provider": ledger.ROUTE, "fixture_tokens": ledger.FIXTURE_TOKENS,
    }
    if policy.shadow_enabled():
        from forven.research_missions import research_policy

        if research_policy.enabled():
            result["coordination_policy"] = True
        result["coordination_shadow"] = True
    if policy.phase2_enabled():
        from forven.research_missions import settings_study
        from forven.research_missions.models import SettingsStudy

        result["phase2_enabled"] = True
        try:
            settings_rule = settings_study.rule_digest()
        except Blocked:
            return result
        result.update(settings_study={
            **SettingsStudy().model_dump(), "rule_digest": settings_rule,
            "claim": settings_study.CLAIM, "control": settings_study.CONTROL,
            "description": ("All four simulated queues were used during development. Replaying them cannot "
                            "independently confirm an improvement. Your settings stay unchanged."),
        })
    return result


def _review_summary(conn: sqlite3.Connection, experiment_id: str) -> dict | None:
    """History only. This inexpensive list projection confers no eligibility or review rights."""
    row = conn.execute(
        """SELECT a.status, EXISTS(
                  SELECT 1 FROM research_reservations b WHERE b.mission_id=r.mission_id
                    AND b.state IN ('held','overrun','conflict')) AS usage_held,
                  (SELECT COUNT(*) FROM research_objections o WHERE o.review_id=r.id AND (
                     (o.severity='material' AND o.kind<>'concern')
                     OR NOT EXISTS(SELECT 1 FROM research_review_responses d WHERE d.objection_id=o.id
                                   AND d.actor='operator' AND d.action IN ('resolved','refuted'))
                  )) AS open_objections
           FROM research_reviews r JOIN research_attempts a ON a.id=r.attempt_id AND a.mission_id=r.mission_id
           WHERE r.experiment_id=? ORDER BY r.rowid DESC LIMIT 1""", (experiment_id,),
    ).fetchone()
    return {**dict(row), "usage_held": bool(row["usage_held"])} if row else None


def _runs(conn: sqlite3.Connection, data: dict) -> list[dict]:
    """Retain the distinction between a missing receipt, unfinished work and an unstarted run."""
    runs = data["declaration"].get("runs", [])
    if not runs:
        return []
    receipts = conn.execute(
        """SELECT e.reference,e.attempt_id,e.measurement_json,a.status,a.lease_until
           FROM research_evidence e LEFT JOIN research_attempts a ON a.id=e.attempt_id
             AND a.experiment_id=e.experiment_id AND a.mission_id=e.mission_id
           WHERE e.experiment_id=? AND e.kind IN ('preview_started','preview') ORDER BY e.rowid""",
        (data["id"],),
    ).fetchall()
    by_ref = {item["reference"]: item for item in data["evidence"] if item["kind"] in ("preview_started", "preview")}
    starts = {}
    saved = {}
    for receipt in receipts:
        ref = receipt["reference"]
        if by_ref[ref]["kind"] == "preview_started":
            starts[ref] = receipt
        elif receipt["measurement_json"]:
            item = json.loads(receipt["measurement_json"])
            if (item.get("plan_digest") == data["plan_digest"] and item.get("preview_id") == ref
                    and not by_ref[ref]["missing_reason"]):
                saved[receipt["attempt_id"], item["scenario"], item["leg"]] = by_ref[ref]
    result = []
    stamp = policy.now()
    for index, run in enumerate(runs):
        ref = f"{data['plan_digest']}/{index}"
        status = "skipped" if data["state"] in {"closed", "cancelled"} else "not_started"
        started = starts.get(ref)
        if started:
            by_ref[ref].update(run)
            active = started["status"] in {"running", "stopping"} and (started["lease_until"] or "") > stamp
            status = "in_progress" if active else "unconfirmed"
            if item := saved.get((started["attempt_id"], run["scenario"], run["leg"])):
                item.update(run)
                status = "measured"
        result.append({**run, "status": status})
    return result


def _experiment(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    data = {key: row[key] for key in (
        "id", "mission_id", "revision", "parent_id", "hypothesis_id", "state", "claim", "control",
        "minimum_trades", "plan_digest", "cutoff", "authored_at", "frozen_at", "conclusion", "reason",
    )}
    data["report"] = json.loads(row["report_json"]) if row["report_json"] else None
    scope = json.loads(row["scope_json"])
    if scope.get("schema_version") == 2:
        data.update(schema_version=2, subject=scope["subject"])
        if row["plan_json"]:
            plan = json.loads(row["plan_json"])
            data["declaration"] = plan["declaration"]
            data["prior_observations"] = len(plan["prior_evidence_ids"])
        if row["report_json"] and (summary := _review_summary(conn, row["id"])):
            data["review_summary"] = summary
        if scope["subject"] == "setting":
            data["minimum_trades"] = None
    data["evidence"] = [dict(e) for e in conn.execute(
        """SELECT e.id,e.kind,e.reference,e.visibility,e.as_of,e.attempt_id,
               CASE WHEN e.kind='workflow' AND NOT EXISTS (
                      SELECT 1 FROM gauntlet_workflows g WHERE g.id=e.reference
                    ) THEN 'The original workflow is no longer available.'
                    WHEN e.kind='strategy' AND NOT EXISTS (
                      SELECT 1 FROM strategies s JOIN gauntlet_workflows g ON g.strategy_id=s.id
                      JOIN research_handoffs h ON h.workflow_id=g.id AND h.experiment_id=e.experiment_id
                      WHERE s.id=e.reference
                    ) THEN 'The original strategy is no longer available.'
                    ELSE e.missing_reason END AS missing_reason
           FROM research_evidence e WHERE e.experiment_id=? ORDER BY e.rowid""", (row["id"],),
    )]
    if data.get("declaration"):
        data["runs"] = _runs(conn, data)
    return data


def _actions(
    mission: sqlite3.Row, pending: int, review: bool, enabled: bool, expired: bool, can_reconcile: bool,
) -> list[str]:
    state = mission["state"]
    actions = ["reconcile"] if can_reconcile else []
    if state in TERMINAL or expired:
        return actions
    actions.append("cancel")
    if state == "active":
        actions.append("pause")
    if state in {"blocked", "paused", "awaiting_decision"} and not pending:
        actions.append("close")
    if enabled and not pending:
        if state in {"draft", "proposed"}:
            actions += ["edit", "start"]
        elif state == "awaiting_decision":
            actions.append("amend")
            if mission["strategy_id"] and not review:
                actions.append("handoff")
        else:
            actions.append("amend")
            if state in {"paused", "blocked"} and not pending and not review:
                actions.append("resume")
    return actions


def _next_action(
    mission: sqlite3.Row, pending: int, review: bool, enabled: bool, expired: bool, can_reconcile: bool,
    *, experiments: list[dict],
) -> str:
    if pending:
        return "Wait for the worker to acknowledge the stop at a safe boundary."
    if can_reconcile:
        return "Reconcile the saved provider receipt. This does not send another request."
    if review:
        return "Usage needs review. A missing or disputed receipt cannot be cleared by retrying."
    state = mission["state"]
    if expired or state in TERMINAL:
        if any(e.get("schema_version") == 2 and e["state"] == "closed" and e["report"] and e["plan_digest"]
               for e in experiments):
            return "See Evidence review for available actions. A new comparison needs a new mission."
        return "Inspect the retained evidence. A new comparison needs a new mission."
    if not enabled:
        return "New work is disabled. You can still inspect history and stop outstanding work."
    if state == "active":
        return "Wait for the simulation worker or pause to review the plan."
    if state == "blocked":
        return "Resolve the recorded blocker, then resume explicitly or close with a partial report."
    if state == "paused":
        return "Review the deadline and remaining limits before resuming."
    if state == "awaiting_decision":
        return "Review the evidence. Close or explicitly submit the registered candidate for independent validation."
    return "Check the exact comparison, source and limits before starting."


def project(conn: sqlite3.Connection, mission: sqlite3.Row) -> dict:
    mission_id = mission["id"]
    attempts = [dict(a) for a in conn.execute(
        """SELECT a.id,a.experiment_id,a.task_id,a.task_display_id,a.step,a.attempt_number,a.status,a.failure_class,
                  a.started_at,a.ended_at,CASE WHEN t.id IS NULL THEN 'The original task is no longer available.'
                  END AS missing_reason FROM research_attempts a LEFT JOIN agent_tasks t ON t.id=a.task_id
                  AND t.display_id=a.task_display_id AND t.agent_id=a.role AND t.type='research_comparison'
           WHERE a.mission_id=? ORDER BY a.rowid""", (mission_id,),
    )]
    reservations = [dict(r) for r in conn.execute(
        """SELECT id,task_id,route,state,max_tokens,max_cost_microusd,settled_tokens,settled_microusd,
                  reason,requested_at,settled_at,provenance,
                  (state='held' AND provider_receipt_json IS NOT NULL) AS can_reconcile FROM research_reservations
           WHERE mission_id=? ORDER BY rowid""", (mission_id,),
    )]
    for reservation in reservations:
        reservation["can_reconcile"] = bool(reservation["can_reconcile"])
    can_reconcile = any(r["can_reconcile"] for r in reservations)
    experiments = [_experiment(conn, row) for row in conn.execute(
        "SELECT * FROM research_experiments WHERE mission_id=? ORDER BY revision", (mission_id,),
    )]
    handoff = conn.execute(
        """SELECT strategy_id,workflow_id,report_id,accepted_at,'accepted' AS status
           FROM research_handoffs WHERE mission_id=?""", (mission_id,),
    ).fetchone()
    missing = None
    if mission["strategy_id"] and not handoff and not conn.execute(
        """SELECT 1 FROM strategies s JOIN agent_tasks t ON t.id=? AND t.display_id=s.origin_task_id
           AND t.strategy_id=s.id AND t.agent_id=s.origin_agent_id WHERE s.id=?""",
        (mission["candidate_task_key"], mission["strategy_id"]),
    ).fetchone():
        missing = "The original developer registration is no longer available."
    stops = sum(a["status"] == "stopping" for a in attempts)
    review = any(r["state"] in {"held", "overrun", "conflict"} for r in reservations)
    # GET is side-effect free. Never promise a resume after the absolute deadline,
    # even on a control-plane-only backend with its worker stopped.
    due = mission["state"] not in TERMINAL and mission["deadline"] <= policy.now()
    enabled = policy.phase2_enabled() if mission["schema_version"] == 2 else policy.enabled()
    actions = _actions(mission, stops, review, enabled and not missing, due, can_reconcile)
    next_action = _next_action(mission, stops, review, enabled, due, can_reconcile, experiments=experiments)
    if "resume" in actions and experiments and any(
        run["status"] == "unconfirmed" for run in experiments[-1].get("runs", [])
    ):
        actions.remove("resume")
        next_action = "A started comparison has no verified result. Close the partial report or declare a new revision."
    return {
        **{key: mission[key] for key in (
            "id", "state", "version", "reason", "stop_reason", "summary", "created_at", "updated_at",
        )},
        **repo.scope(mission), "limits": {k: mission[k] for k in LIMIT_FIELDS},
        "usage": ledger.totals(conn, mission_id), "attempts": attempts,
        "reservations": reservations, "experiments": experiments, "pending_stops": stops,
        "strategy_missing_reason": missing, "handoff": dict(handoff) if handoff else None,
        **({"initiator": mission["initiator"]} if mission["initiator"] != OPERATOR else {}),
        "allowed_actions": actions if mission["initiator"] == OPERATOR else [
            action for action in actions if action in {"cancel", "pause", "close", "reconcile"}
        ],
        "next_action": ("This delegated attempt stopped. Review its receipts before asking a new question."
                        if mission["initiator"] != OPERATOR and mission["state"] in ("blocked", "paused")
                        else missing or next_action),
        "deadline_elapsed": due,
        **(portfolio.mission_fields(conn, mission, due) if portfolio.is_paper_mission(mission) else {}),
    }


def detail(mission_id: str) -> dict:
    with get_db() as conn:
        conn.execute("BEGIN")
        return project(conn, repo.public_mission(conn, mission_id))


def list_missions(*, state: State | None = None, cursor: int | None = None, limit: int = 25) -> dict:
    reason = policy.disabled_reason()
    available = capability()
    if not available["rule_digest"]:
        reason = reason or "The installed comparison cannot be verified. History remains available."
    with get_db() as conn:
        conn.execute("BEGIN")
        rows = conn.execute(
            repo.MISSIONS + """WHERE m.owner=? AND COALESCE(s.subject,'strategy')<>'review'
               AND (? IS NULL OR m.state=?) AND (? IS NULL OR m.sequence<?) ORDER BY m.sequence DESC LIMIT ?""",
            (OPERATOR, state, state, cursor, cursor, limit + 1),
        ).fetchall()
        return {
            "enabled": reason is None, "disabled_reason": reason, "capability": available,
            "items": [project(conn, row) for row in rows[:limit]],
            "next_cursor": str(rows[limit - 1]["sequence"]) if len(rows) > limit else None,
        }


def experiment(experiment_id: str) -> dict:
    with get_db() as conn:
        conn.execute("BEGIN")
        row = conn.execute(
            """SELECT e.* FROM research_experiments e JOIN research_missions m ON e.mission_id=m.id
               WHERE e.id=? AND m.owner=?""", (experiment_id, OPERATOR),
        ).fetchone()
        if row is None:
            raise MissionError("Experiment not found in this profile.", 404)
        data = _experiment(conn, row)
        # Return the frozen scientific declaration, never a task prompt or a candle series.
        data["plan"] = json.loads(row["plan_json"]) if row["plan_json"] else None
        data["scope"] = json.loads(row["scope_json"])
        return data


def events(mission_id: str, *, cursor: int = 0, limit: int = 50) -> dict:
    with get_db() as conn:
        conn.execute("BEGIN")
        mission = repo.public_mission(conn, mission_id)
        rows = conn.execute(
            """SELECT sequence,actor,action,from_state,to_state,reason,created_at,version
               FROM research_events WHERE mission_id=? AND sequence>? ORDER BY sequence LIMIT ?""",
            (mission_id, cursor, limit + 1),
        ).fetchall()
        items = [dict(row) for row in rows[:limit]]
        # Review events belong to separate budgets, even after the parent has
        # closed. Match review_state.project across all rounds without opening
        # source files or exposing child missions through this cursor.
        review_versions = {
            row["experiment_id"]: row["version"] for row in conn.execute(
                """SELECT r.experiment_id,COUNT(*)+1 AS version
                   FROM research_experiments x JOIN research_reviews r ON r.experiment_id=x.id
                   JOIN research_events e ON e.mission_id=r.mission_id
                   WHERE x.mission_id=? GROUP BY r.experiment_id""", (mission_id,),
            )
        } if mission["schema_version"] == 2 else {}
        return {
            "version": mission["version"], "items": items, "has_more": len(rows) > limit,
            "review_versions": review_versions,
            "next_cursor": str(items[-1]["sequence"]) if items else str(cursor) if cursor else None,
        }
