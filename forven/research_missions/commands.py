"""Operator decisions. State, evidence links, command receipts and events commit together."""

from __future__ import annotations

import sqlite3

from forven.db import get_db_immediate, kv_read_scope
from forven.research_missions import budgets, experiments, lifecycle, policy, portfolio, queries, receipts, repository as repo
from forven.research_missions.models import Blocked, Command, CreateMission, MissionError, OPERATOR, TERMINAL


def create(request: CreateMission) -> dict:
    # Preserve the exact idempotency identity of every Phase 1 submission.
    exclude = {"subject", "study"} if request.subject == "strategy" else set()
    digest = repo.digest(request.model_dump(mode="json", exclude=exclude))
    key = request.submission_id
    with get_db_immediate() as conn, kv_read_scope(connection=conn):
        prior = receipts.replay(conn, "create", "-", key, digest)
        if prior is not None:
            return prior
        policy.require_enabled()
        extended = policy.phase2_enabled()
        if request.subject == "setting" and not extended:
            raise MissionError("Isolated settings studies are disabled.", 503)
        now = policy.now()
        policy.validate_limits(request.limits, now)
        candidate_digest = candidate_task_key = None
        try:
            if request.strategy_id:
                from forven.research_missions import candidate

                candidate_digest, candidate_task_key = candidate.registration(conn, request.strategy_id)
            rule_digest = experiments.rule_digest
            if request.subject == "setting":
                from forven.research_missions import settings_study

                rule_digest = settings_study.rule_digest
            if request.rule_digest != rule_digest():
                raise MissionError("The available comparison has changed. Review its rule before creating a draft.")
        except Blocked as exc:
            raise MissionError(str(exc), 422 if request.strategy_id else 503) from exc
        mission_id = repo.new_id()
        limits = request.limits
        conn.execute(
            """INSERT INTO research_missions
               (id,objective,origin,owner,state,version,market,timeframe,source,rule_digest,strategy_id,candidate_digest,candidate_task_key,
                max_experiments,max_tokens,max_cost_microusd,deadline,created_at,updated_at)
               VALUES(?,?,'operator',?,'draft',1,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (mission_id, request.objective, OPERATOR, request.market or "", request.timeframe or "", request.source,
             request.rule_digest, request.strategy_id, candidate_digest, candidate_task_key,
             limits.max_experiments, limits.max_tokens, limits.max_cost_microusd,
             limits.deadline, now, now),
        )
        if extended:
            conn.execute(
                "INSERT INTO research_studies(mission_id,schema_version,subject,study_json) VALUES(?,2,?,?)",
                (mission_id, request.subject, repo.encode(request.study.model_dump()) if request.study else None),
            )
        repo.event(conn, mission_id, "create", now, actor=OPERATOR, command_id=key,
                   payload={"limits": limits.model_dump(), "source": request.source, "rule": request.rule_digest})
        return receipts.record(conn, "create", "-", key, digest, mission_id, 0, now)


def _begin(conn: sqlite3.Connection, mission: sqlite3.Row, command: Command, now: str) -> None:
    experiment = lifecycle.plan(conn, mission, now)
    try:
        details = lifecycle.enqueue(conn, mission, experiment, now)
    except Blocked as exc:
        lifecycle.block_experiment(conn, experiment, exc.code)
        repo.change(conn, mission, "blocked", command.action, now, reason=str(exc), actor=OPERATOR,
                    command_id=command.command_id, payload={"code": exc.code, "experiment_id": experiment["id"]})
        return
    repo.change(conn, mission, "active", command.action, now, actor=OPERATOR, command_id=command.command_id,
                reason=command.reason, payload=details)


def _revise(conn: sqlite3.Connection, mission: sqlite3.Row, command: Command, now: str) -> None:
    limits = {key: mission[key] for key in queries.LIMIT_FIELDS}
    if command.limits:
        policy.validate_limits(command.limits, now)
        limits = command.limits.model_dump()
    source = command.source or mission["source"]
    if mission["subject"] == "setting" and source != "synthetic":
        raise MissionError("A settings experiment runs only on an isolated replay.", 422)
    objective = command.objective or mission["objective"]
    scientific = source != mission["source"] or objective != mission["objective"]
    if source != "local" and mission["strategy_id"]:
        raise MissionError("This draft names a local candidate. Use a separate draft for a synthetic comparison.")
    if scientific and mission["state"] == "awaiting_decision":
        raise MissionError("The comparison is complete. Use a new mission for another question.")
    if not scientific and all(limits[k] == mission[k] for k in limits):
        raise MissionError("The proposed change is identical to the current mission.")
    state = mission["state"]
    attempt = repo.current_attempt(conn, mission["id"])
    if attempt and attempt["status"] == "stopping":
        raise MissionError("Wait for the pending stop before amending this mission.")
    if scientific and state == "active":
        raise MissionError("Pause and inspect this comparison before changing its question or inputs.")
    reason = command.reason
    if state == "active" or (scientific and attempt):
        # No lease created under an older budget may silently inherit new authority.
        lifecycle.request_stop(conn, mission["id"], now, pause=not scientific, reason=reason or "Changed scope")
        state = "paused"
    conn.execute(
        """UPDATE research_missions SET objective=?,source=?,max_experiments=?,max_tokens=?,
               max_cost_microusd=?,deadline=? WHERE id=?""",
        (objective, source, limits["max_experiments"], limits["max_tokens"], limits["max_cost_microusd"],
         limits["deadline"], mission["id"]),
    )
    details = {"source": source, "limits": limits, "scope_changed": scientific}
    if command.action == "amend" and state != "awaiting_decision":
        updated = repo.get(conn, mission["id"])
        experiment = lifecycle.plan(conn, updated, now)
        details["experiment_id"] = experiment["id"]
        try:
            budgets.admit(conn, updated, experiment)
        except Blocked as exc:
            state, reason = "blocked", str(exc)
            lifecycle.block_experiment(conn, experiment, exc.code)
            details.update({"code": exc.code, "operator_reason": command.reason})
        else:
            state = "paused"
    repo.change(conn, mission, state, command.action, now, reason=reason, summary=mission["summary"],
                actor=OPERATOR, command_id=command.command_id, payload=details)


def _reconcile(conn: sqlite3.Connection, mission: sqlite3.Row, command: Command, now: str) -> None:
    message = budgets.reconcile(conn, mission["id"], command.reservation_id, now)
    # A late receipt may advance the audit version but never reopen or extend work.
    conn.execute("UPDATE research_missions SET version=version+1,updated_at=? WHERE id=?", (now, mission["id"]))
    repo.event(conn, mission["id"], "reconcile", now, actor=OPERATOR, command_id=command.command_id,
               reason=command.reason, payload={"receipt_id": command.reservation_id, "result": message or "settled"})


def _apply(conn: sqlite3.Connection, mission: sqlite3.Row, command: Command, now: str) -> None:
    current = queries.project(conn, mission)
    if command.expected_version != mission["version"]:
        raise MissionError("The mission changed. Review its current state before deciding.", current=current)
    action = command.action
    if mission["initiator"] != OPERATOR and action not in {"cancel", "pause", "close", "reconcile"}:
        raise MissionError("Delegated work is limited to its original mandate. Start a new directed question.")
    if action in {"edit", "start", "amend", "resume"}:
        policy.require_enabled()
        if mission["schema_version"] == 2 and not policy.phase2_enabled():
            raise MissionError("Phase 2 is disabled. You can still read the report and stop work.", 503)
    if action == "reconcile" and action not in current["allowed_actions"]:
        raise MissionError("No matching held provider receipt is available. The allowance remains unchanged.",
                           current=current)
    if action not in current["allowed_actions"]:
        raise MissionError("That action is unavailable in the current mission state.", current=current)
    if portfolio.is_paper_mission(mission) and action != "cancel":
        portfolio.apply_mission(conn, mission, action, now, command.command_id, command.reason)
    elif action in {"start", "resume"}:
        _begin(conn, mission, command, now)
    elif action in {"edit", "amend"}:
        _revise(conn, mission, command, now)
    elif action == "pause":
        reason = command.reason or "Paused by the operator."
        lifecycle.request_stop(conn, mission["id"], now, pause=True, reason=reason)
        repo.change(conn, mission, "paused", "pause", now, reason=reason, actor=OPERATOR, command_id=command.command_id)
    elif action in {"cancel", "close"}:
        lifecycle.end(conn, mission, "cancelled" if action == "cancel" else "completed", action, now,
                      reason=command.reason, actor=OPERATOR, command_id=command.command_id)
    elif action == "reconcile":
        _reconcile(conn, mission, command, now)
    else:
        raise MissionError("Unknown mission action.", 422)


def execute(mission_id: str, command: Command) -> dict:
    digest = repo.digest(command.model_dump(mode="json"))
    action, key = command.action, command.command_id
    if action == "handoff":
        from forven.research_missions.handoff import submit

        return submit(mission_id, command, digest)
    with get_db_immediate() as conn, kv_read_scope(connection=conn):
        mission = repo.public_mission(conn, mission_id)
        prior = receipts.replay(conn, action, mission_id, key, digest)
        if prior is not None:
            return prior
        now = policy.now()
        if mission["state"] not in TERMINAL and mission["deadline"] <= now:
            lifecycle.expire(conn, mission, now)
            _settle_delegation(conn, mission)
            expired = queries.project(conn, repo.get(conn, mission_id))
        else:
            try:
                _apply(conn, mission, command, now)
                if action in ("pause", "cancel", "close"):
                    _settle_delegation(conn, mission)
            except MissionError as exc:
                if exc.status == 409 and exc.current is None:
                    exc.current = queries.project(conn, mission)
                raise
            return receipts.record(conn, action, mission_id, key, digest, mission_id, command.expected_version, now)
    # Commit the expiry even when rejecting a racing command.
    raise MissionError("The deadline elapsed before this decision.", current=expired)


def _settle_delegation(conn: sqlite3.Connection, mission: sqlite3.Row) -> None:
    if mission["initiator"] != OPERATOR:
        from forven.research_missions import mandates

        mandates.settle(conn, mission_id=mission["id"])
