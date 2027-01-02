"""Local rehearsal assignments. Never grant a model, tool, review or strategy privilege.

The coordinator owns the decision, current grant, expiry and evidence. This
module fences the worker in the same writer. The comparison service still
owns admission, leases, billing, and verification of its dedicated task.
"""

from __future__ import annotations

import json
import re
import sqlite3

from forven import roster
from forven.research_missions import authority_schema
from forven.db import agent_task_is_retired, kv_read_scope
from forven.research_missions import policy, repository as repo
from forven.research_missions.models import MissionError
from forven.strategy_creation import creation_settings, creation_task_counts
from forven.system_pause import is_system_paused

install_schema = authority_schema.install_assignments
_VERSION = 1
# Neither path exposes the general agent runner, its tools, MCP or private
# context. A new effect, different input boundary or model requires a new spec.
_REQUIREMENTS = {
    "comparison": {
        "worker": "simulation-agent", "task": "research_comparison", "context": "mission",
        "input": "frozen pair", "completion": "verified comparison receipt", "budget": "mission",
    },
    "research": {
        "worker": "quant-researcher", "task": "local_evidence", "context": "research",
        "input": "selected evidence", "completion": "local decision receipt", "budget": "no spend",
    },
}
_RESERVED = set(roster.LIVE_AGENTS) | set(roster.DEPRECATED_AGENT_IDS) | set(roster.LEGACY_AGENT_ALIASES) | {"ceo"}
_PIN = "The pinned worker is unavailable. Review that assignment before continuing."
_UNAVAILABLE = "No eligible worker is available for this operation."
_CHANGED = "The worker or permission changed. Reconcile the original assignment before continuing."


def _require(conn: sqlite3.Connection) -> None:
    if not conn.in_transaction:
        raise RuntimeError("A research assignment requires its caller's transaction.")
    if not policy.shadow_enabled():
        raise MissionError("Worker assignments require the isolated paper rehearsal.", 503)


def _bindable(agent_id: str) -> bool:
    return (agent_id == _REQUIREMENTS["research"]["worker"]
            or (bool(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}", agent_id))
                and agent_id.lower() not in _RESERVED and not roster.is_experiment_review(agent_id)))


def bind(
    conn: sqlite3.Connection, agent_id: str, *, identity: str, expected_version: int, enabled: bool, preference: int = 100,
) -> dict:
    """Operator-only choice for deterministic evidence analysis, scoped to this incarnation."""
    _require(conn)
    if (type(enabled) is not bool or type(expected_version) is not int or expected_version < 0
            or type(preference) is not int or not 0 <= preference <= 1000):
        raise MissionError("Choose a valid binding revision and preference.", 422)
    row = conn.execute("""
        SELECT a.enabled,COALESCE((SELECT MAX(version) FROM research_worker_bindings WHERE identity=w.identity),0)
        FROM agents a JOIN research_worker_identities w ON w.agent_id=a.id WHERE a.id=? AND w.identity=?
    """, (agent_id, identity)).fetchone()
    if not row or row[1] != expected_version or not _bindable(agent_id):
        raise MissionError("Refresh the roster and choose a current research worker.")
    if enabled and (row[0] != 1 or agent_task_is_retired(conn, agent_id, "local_evidence")):
        raise MissionError("Enable an eligible worker before binding this operation.")
    conn.execute("""
        INSERT INTO research_worker_bindings(identity,version,enabled,preference,changed_at) VALUES(?,?,?,?,?)
    """, (identity, expected_version + 1, int(enabled), preference, policy.now()))
    return inspect(conn, "research")


def _restriction(conn: sqlite3.Connection, operation: str, owns_slot: bool) -> str | None:
    if operation not in _REQUIREMENTS:
        return "This operation has no supported worker assignment."
    if not policy.shadow_enabled():
        return "Worker assignments require the isolated paper rehearsal."
    with kv_read_scope(connection=conn):
        if is_system_paused():
            return "The system is paused."
        if operation == "comparison":
            used = creation_task_counts(connection=conn)["in_flight"]
            if used - int(owns_slot) >= creation_settings()["max_in_flight"]:
                return "All shared research slots are in use."
    return None


def _candidates(
    conn: sqlite3.Connection, operation: str, *, decision_id: str | None = None, task_id: int | None = None,
) -> list[dict]:
    """Use one snapshot, including current tool restrictions. Never consult role wording for authorization."""
    hold = _restriction(conn, operation, task_id is not None)
    requirement = _REQUIREMENTS.get(operation, {})
    rows = conn.execute("""
        SELECT a.id,a.enabled,w.identity,w.revision,b.version,b.enabled AS permission,b.preference,
               EXISTS(SELECT 1 FROM research_worker_assignments x WHERE x.agent_id=a.id
                      AND x.ended_at IS NULL AND x.decision_id IS NOT ?) AS occupied,
               EXISTS(SELECT 1 FROM agent_tasks t WHERE t.agent_id=a.id AND t.id IS NOT ?
                      AND t.status IN ('pending','running','mission_pending','mission_running')) AS busy,
               EXISTS(SELECT 1 FROM agent_toolset_overrides o WHERE o.agent_id=a.id
                      AND o.context='research' AND o.tool_name='category:research' AND o.enabled<>1) AS denied
        FROM agents a LEFT JOIN research_worker_identities w ON w.agent_id=a.id
        LEFT JOIN research_worker_bindings b ON b.identity=w.identity AND b.version=(
            SELECT MAX(version) FROM research_worker_bindings WHERE identity=w.identity)
        WHERE a.id IS NOT NULL ORDER BY a.id
    """, (decision_id, task_id))
    candidates = []
    for row in rows:
        agent_id = row["id"]
        bindable = operation == "research" and _bindable(agent_id)
        bound = agent_id == requirement.get("worker")
        if bindable and row["version"] is not None:
            bound = row["permission"] == 1
        reason = hold
        if not row["identity"] or row["enabled"] != 1:
            reason = "The worker is disabled or its identity is unavailable."
        elif agent_task_is_retired(conn, agent_id, requirement.get("task")) or roster.is_experiment_review(agent_id):
            reason = "Retired and independent review identities cannot accept this assignment."
        elif not bound:
            reason = ("No active research binding for this worker." if bindable
                      else "This worker cannot perform this operation.")
        elif bindable and row["denied"]:
            reason = "Research tools are disabled for this worker."
        elif row["occupied"] or (decision_id is None and row["busy"]):
            reason = "The worker already has an assignment."
        candidates.append({
            "agent_id": agent_id, "identity": row["identity"], "enabled": row["enabled"] == 1,
            "bindable": bindable, "bound": bound, "eligible": reason is None, "reason": reason,
            "preference": row["preference"] if bindable and row["preference"] is not None else 100,
            "binding_version": (row["version"] or 0) if bindable else 0,
            "configuration_digest": repo.digest([_VERSION, requirement, row["identity"], row["revision"]]),
        })
    return candidates


def _inspect(
    conn: sqlite3.Connection, operation: str, pinned: str | None, *,
    decision_id: str | None = None, task_id: int | None = None,
) -> dict:
    candidates = _candidates(conn, operation, decision_id=decision_id, task_id=task_id)
    eligible = [c for c in candidates if c["eligible"] and (pinned is None or c["agent_id"] == pinned)]
    selected = min(eligible, key=lambda c: (c["preference"], c["agent_id"]), default=None)
    reason = None
    if not selected:
        preferred = pinned if pinned is not None else _REQUIREMENTS.get(operation, {}).get("worker")
        reason = next((c["reason"] for c in candidates if c["agent_id"] == preferred), None)
        if not reason:
            reason = _PIN if pinned is not None else _UNAVAILABLE
    return {"operation": operation, "version": _VERSION, "selected": selected["agent_id"] if selected else None,
            "reason": reason, "candidates": candidates}


def inspect(conn: sqlite3.Connection, operation: str, *, pinned: str | None = None) -> dict:
    """Read-only fit for this step. The coordinator separately checks source, grant and expiry."""
    return _inspect(conn, operation, pinned)


def snapshot(conn: sqlite3.Connection, decision_id: str) -> dict | None:
    row = conn.execute("SELECT * FROM research_worker_assignments WHERE decision_id=?", (decision_id,)).fetchone()
    if not row:
        return None
    return {**dict(row), "alternatives": json.loads(row["alternatives"])}


def _linked(conn: sqlite3.Connection, request: dict) -> None:
    if request["operation"] == "research":
        if request["attempt_id"] is not None or request["task_id"] is not None:
            raise MissionError("An evidence assignment cannot claim an agent task.")
        return
    if request["operation"] != "comparison":
        raise MissionError("This operation has no supported worker assignment.")
    from forven.research_missions import dispatch

    # Reuse the existing check for task source, display ID, payload and owner.
    # _live additionally evaluates the mandate and would re-enter this method.
    try:
        dispatch._linked(conn, request["task_id"])
    except dispatch.DispatchBlocked as exc:
        raise MissionError("The original comparison task or attempt is unavailable.") from exc
    if not conn.execute("""
        SELECT 1 FROM research_attempts a JOIN agent_tasks t ON t.id=a.task_id AND t.display_id=a.task_display_id
            AND t.agent_id=a.role
        WHERE a.id=? AND a.mission_id=? AND a.task_id=? AND a.role='simulation-agent'
            AND a.step='paired' AND a.experiment_id IS NOT NULL AND t.strategy_id IS NULL
            AND t.type='research_comparison' AND t.assigned_by='brain'
            AND ((a.status='queued' AND t.status='mission_pending') OR
                 (a.status='running' AND t.status='mission_running') OR
                 (a.status='paused' AND t.status='mission_paused'))
    """, (request["attempt_id"], request["mission_id"], request["task_id"])).fetchone():
        raise MissionError("The original comparison task or attempt is unavailable.")


def assign(
    conn: sqlite3.Connection, decision_id: str, operation: str, *, pinned: str | None = None,
    evidence_digest: str, policy_version: int, grant_id: str | None = None, mission_id: str | None = None,
    attempt_id: str | None = None, task_id: int | None = None,
) -> dict:
    """Persist only the exact selection. No assignment creates a task or executes a tool."""
    _require(conn)
    if (not decision_id or type(policy_version) is not int or policy_version < 0
            or not re.fullmatch(r"[a-f0-9]{64}", evidence_digest)):
        raise MissionError("The assignment requires a verified decision and evidence revision.")
    request = dict(decision_id=decision_id, operation=operation, version=_VERSION, evidence_digest=evidence_digest,
                   policy_version=policy_version, grant_id=grant_id, mission_id=mission_id,
                   attempt_id=attempt_id, task_id=task_id)
    prior = snapshot(conn, decision_id)
    if prior:
        if any(prior[k] != value for k, value in request.items()) or (pinned is not None and pinned != prior["agent_id"]):
            raise MissionError("A decision cannot be assigned to different work.")
        return recheck(conn, decision_id)
    _linked(conn, request)
    view = _inspect(conn, operation, pinned, task_id=task_id)
    if not view["selected"]:
        raise MissionError(view["reason"])
    selected = next(c for c in view["candidates"] if c["agent_id"] == view["selected"])
    alternatives = [{key: c[key] for key in ("agent_id", "eligible", "reason")} for c in view["candidates"]]
    request.update({k: selected[k] for k in ("agent_id", "identity", "binding_version", "configuration_digest")})
    request.update(assigned_at=policy.now(), alternatives=repo.encode(alternatives))
    conn.execute(f"""
        INSERT INTO research_worker_assignments({','.join(request)}) VALUES({','.join('?' for _ in request)})
    """, tuple(request.values()))
    return snapshot(conn, decision_id)


def recheck(conn: sqlite3.Connection, decision_id: str) -> dict:
    """Revalidate the exact worker. Never choose a successor for an existing decision."""
    _require(conn)
    assignment = snapshot(conn, decision_id)
    if not assignment or assignment["ended_at"] is not None or assignment["version"] != _VERSION:
        raise MissionError(_CHANGED)
    _linked(conn, assignment)
    view = _inspect(conn, assignment["operation"], assignment["agent_id"], decision_id=decision_id,
                    task_id=assignment["task_id"])
    worker = next((c for c in view["candidates"] if c["agent_id"] == view["selected"]), None)
    if not worker or any(worker[k] != assignment[k] for k in ("identity", "binding_version", "configuration_digest")):
        raise MissionError(_CHANGED)
    return assignment


def finish(conn: sqlite3.Connection, decision_id: str) -> None:
    """Release after the caller reconciles the outcome, even on rollback or revocation."""
    if not conn.in_transaction:
        raise RuntimeError("Release an assignment in its caller's transaction.")
    conn.execute("UPDATE research_worker_assignments SET ended_at=? WHERE decision_id=? AND ended_at IS NULL",
                 (policy.now(), decision_id))
