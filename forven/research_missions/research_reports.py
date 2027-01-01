"""Read-only evidence and receipt checks for the isolated coordination report."""

from __future__ import annotations

import sqlite3

from forven.research_contract import get_effective_research_settings
from forven.research_missions import assessments, budgets, ledger, repository as repo, shadow_backlog, shadow_readiness
from forven.research_missions.models import Blocked, MissionError, SettingsStudy
from forven.strategy_creation import creation_settings
from forven.work_budget import WorkDeadlineExceeded, check_work_budget

MAX_CHECKS = 32


def comparison(conn: sqlite3.Connection, mission: sqlite3.Row) -> tuple[str, bool]:
    """Report the current conclusion and whether the original spend is unverified."""
    check_work_budget()
    key = mission["id"]
    exp = repo.latest(conn, key)
    try:
        ledger.check_receipts(conn, key)
        # A lost mission reservation can leave a profile call behind, even
        # for a worker that stopped before writing its comparison report.
        if conn.execute("""
            SELECT 1 FROM research_attempts a JOIN agent_call_reservations c ON c.task_id=a.task_id
            WHERE a.mission_id=? AND NOT EXISTS (
                SELECT 1 FROM research_reservations r WHERE r.id=c.id AND r.mission_id=a.mission_id
            ) LIMIT 1
        """, (key,)).fetchone():
            return "unverified", True
        if exp and (exp["consumed_at"] or exp["report_json"]):
            budgets.require_verified(conn, exp)
    except (Blocked, ValueError, KeyError, TypeError, RecursionError, OverflowError):
        return "unverified", True
    if not exp or not exp["report_json"] or not exp["consumed_at"]:
        return ("unverified", not exp) if mission["state"] == "completed" else (mission["state"], False)
    snapshot = conn.execute("SELECT * FROM research_assessments WHERE experiment_id=?", (exp["id"],)).fetchone()
    if not snapshot or (mission["subject"] == "strategy" and shadow_readiness._credential_store_present(conn)):
        return "unverified", False
    try:
        # Pure reconstruction from the four frozen measurements. No backtest,
        # scheduler replay, protected evaluation or review is launched here.
        assessments.current(conn, exp, snapshot)
    except WorkDeadlineExceeded:
        raise
    except Blocked as exc:
        changed = exc.code in ("stale", "inputs_changed", "policy_changed", "scope_changed")
        return ("stale" if changed else "unverified"), exc.code == "usage_review"
    except (MissionError, ValueError, TypeError, KeyError, RecursionError, OverflowError):
        return "unverified", False
    return exp["conclusion"], False


def setting_diff(
    outcome: str | None, *, conn: sqlite3.Connection | None = None, baseline: str | None = None,
) -> dict:
    """Describe the authorized offline comparison, not an applied setting change."""
    study = SettingsStudy()
    current = None
    try:
        settings = get_effective_research_settings()
        if type(settings.get("strategy_creation_max_in_flight")) is int:
            current = creation_settings()["max_in_flight"]
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
        pass
    reason = None
    if conn is not None:
        revision = shadow_backlog.baseline(conn)
        if not revision or not baseline:
            reason = "The original or current queue configuration is unavailable."
        elif revision != baseline:
            reason = "The effective queue settings, schedule, route or worker capacity changed."
    if current is None:
        reason = "Current queue settings are unavailable."
    return {
        "reason": reason,
        "setting": study.setting, "baseline": study.baseline, "variant": study.variant, "current": current,
        "stale": bool(reason) or current != study.baseline or outcome in ("stale", "unverified"),
        "rollback": "No setting was changed. A separate authorized change would need to restore the saved baseline.",
        "uncertainty": "The four simulated queues cannot establish the cause of a delay or predict actual throughput.",
    }


def contributions(
    conn: sqlite3.Connection, cohort: str, bounds: tuple[str, str, str],
    checked: dict[str, dict], started: int,
) -> dict:
    """Group the newest starts without consulting today's roster or repeating evidence checks."""
    # An assignment pins one paired task, or just an observer for paper.
    # Count only calls attributable to that task. Never infer a provider from
    # the worker's settings, proposed route, or a different step in the mission.
    check_work_budget()
    rows = conn.execute("""WITH admitted AS (""" + cohort + """
            AND x.mission_id IS NOT NULL ORDER BY d.sequence DESC LIMIT ?
        )
        SELECT c.id, c.brain_id, c.scope, c.state, a.agent_id, a.identity, a.operation,
               a.version, a.binding_version, a.configuration_digest, t.status, t.failure_class,
               COUNT(*) FILTER (WHERE r.state='settled') AS calls,
               COUNT(*) FILTER (WHERE r.state='settled' AND r.route=? AND r.price_basis=?) AS local_calls,
               COUNT(*) FILTER (WHERE r.state NOT IN ('settled','released')) AS unresolved,
               COALESCE(SUM(r.settled_microusd),0) AS spend
        FROM admitted c
        LEFT JOIN research_worker_assignments a
            ON a.decision_id=c.id AND a.mission_id=c.mission_id AND a.evidence_digest=c.evidence_digest
            AND a.policy_version=c.policy_version AND a.grant_id=c.grant_id AND a.assigned_at<=?
            AND a.operation=CASE WHEN c.scope='paper_gap' THEN 'research' ELSE 'comparison' END
        LEFT JOIN research_attempts t ON t.id=a.attempt_id AND t.task_id=a.task_id
            AND t.mission_id=a.mission_id AND t.role=a.agent_id AND t.step='paired'
        LEFT JOIN research_reservations r ON r.task_id=t.task_id AND r.mission_id=t.mission_id AND r.requested_at<=?
        GROUP BY c.id ORDER BY c.sequence DESC
    """, (*bounds, MAX_CHECKS, ledger.ROUTE, ledger.MODEL, bounds[1], bounds[1])).fetchall()
    groups: dict[tuple, dict] = {}
    unattributed = 0
    for row in rows:
        paper = row["scope"] == "paper_gap"
        if not row["identity"] or (not paper and not row["status"]):
            unattributed += 1
            continue
        item = checked.get(row["id"], {})
        incomplete = not paper and (
            item.get("receipt_hold", True) or row["unresolved"] or row["calls"] != row["local_calls"]
        )
        # The pilot supports one deterministic fixture. Unknown or absent
        # receipts never credit that route, even when it was planned.
        routed = row["calls"] and not incomplete
        fields = {k: row[k] for k in (
            "identity", "agent_id", "operation", "scope", "version", "binding_version", "configuration_digest",
        )}
        fields.update(route=ledger.ROUTE if routed else None, model=ledger.MODEL if routed else None)
        group = groups.setdefault(tuple(fields.values()), {
            **fields, "sources": [], "assignments": 0, "attempts": 0, "failed_attempts": 0,
            "completed": 0, "verified": 0, "negative": 0, "inconclusive": 0, "unverified": 0,
            "held": 0, "stopped": 0, "pending": 0, "calls": 0, "unresolved": 0, "settled_microusd": 0,
        })
        group["sources"].append({"decision_id": row["id"], "brain_id": row["brain_id"]})
        group["assignments"] += 1
        group["attempts"] += int(row["status"] is not None)
        group["failed_attempts"] += int(
            row["status"] in ("failed", "interrupted") or
            (row["status"] == "blocked" and row["failure_class"] in
             ("timeout", "worker_error", "lost_lease", "lease_expired", "interrupted"))
        )
        if incomplete:
            group["unresolved"] += 1
            group["settled_microusd"] = None
        else:
            group["calls"] += row["calls"]
            if group["settled_microusd"] is not None:
                group["settled_microusd"] += row["spend"]
        state = row["state"]
        group[state if state in ("completed", "held", "stopped") else "pending"] += 1
        if state == "completed":
            outcome = item.get("outcome") if not incomplete else None
            if outcome in ("supported_in_scope", "contradicted"):
                group["verified"] += 1
                group["negative"] += int(outcome == "contradicted")
            else:
                group["inconclusive" if outcome == "inconclusive" else "unverified"] += 1
    return {"items": list(groups.values()), "covered": len(rows) - unattributed,
            "unattributed": unattributed, "truncated": len(rows) < started}
