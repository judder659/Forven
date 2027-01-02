"""Versioned commands for one authorized round and append-only evidence-linked dispositions."""

from __future__ import annotations

import json
import sqlite3

from forven.db import get_db, get_db_immediate
from forven.research_missions import (
    assessments, budgets, policy, repository as repo, review_author, review_protocol as protocol, review_sources,
    review_state, review_tasks, review_worker,
)
from forven.research_missions.models import MissionError, OPERATOR


def _experiment(conn: sqlite3.Connection, target: str, *, response: bool) -> sqlite3.Row:
    if response:
        row = conn.execute("SELECT experiment_id FROM research_reviews WHERE id=?", (target,)).fetchone()
        if not row:
            raise MissionError("Review not found in this profile.", 404)
        target = row["experiment_id"]
    return assessments.experiment(conn, target)


def _decide(
    conn: sqlite3.Connection, current: dict, command: protocol.ReviewCommand, now: str,
    checked_plan: review_sources.CheckedSource | None,
) -> None:
    if (command.action not in current["allowed_actions"] or command.packet_digest != current["packet_digest"]
            or command.max_cost_microusd != current["terms"]["max_cost_microusd"]
            or command.max_tokens != current["terms"]["max_tokens"]):
        raise MissionError("The review, evidence or terms changed. Refresh before deciding.", current=current)
    if command.action == "request":
        review_tasks.enqueue(conn, current["experiment_id"], command, now)
    elif command.action == "reconcile":
        mission_id = current["review"]["mission_id"]
        receipts = conn.execute(
            """SELECT id FROM research_reservations WHERE mission_id=? AND state='held'
               AND provider_receipt_json IS NOT NULL""", (mission_id,),
        ).fetchall()
        if len(receipts) != 1:
            raise MissionError("No single saved review receipt can be reconciled.")
        message = budgets.reconcile(conn, mission_id, receipts[0]["id"], now)
        repo.event(conn, mission_id, "reconcile", now, actor=OPERATOR, command_id=command.command_id,
                   reason=command.reason, payload={"receipt_id": receipts[0]["id"], "result": message or "settled"})
        mission = repo.get(conn, mission_id)
        attempt = repo.current_attempt(conn, mission_id)
        if (attempt and attempt["status"] == "paused"
                and not review_worker.recover(conn, mission, attempt, now, checked_plan)):
            review_tasks.stop(conn, mission, now, "The receipt was processed. Review authority is unavailable.",
                              code="review_unavailable")
    else:
        mission = repo.get(conn, current["review"]["mission_id"])
        review_tasks.stop(conn, mission, now, command.reason, code="cancel", actor=OPERATOR, command_id=command.command_id)


def _respond(
    conn: sqlite3.Connection, target: str, current: dict, command: protocol.ResponseCommand, now: str,
) -> None:
    review = current["review"]
    if not review or review["id"] != target or current["state"] != "reviewed":
        raise MissionError("This first review is no longer current.", current=current)
    item = next((o for o in review["objections"] if o["id"] == command.objection_id), None)
    if not item or command.action not in item["allowed_actions"]:
        raise MissionError("This objection or response round is no longer available.", current=current)
    if not set(command.evidence_ids) <= set(current["evidence_ids"]) or not (
        set(command.evidence_ids) & set(item["evidence_ids"])
    ):
        raise MissionError("Cite evidence from this objection and comparison only.", 422)
    actor, action, reason = OPERATOR, command.action, command.reason
    if command.action == "ask_author":
        if command.evidence_ids != item["evidence_ids"]:
            raise MissionError("Request the original cited observations in their recorded order.", 422)
        actor, reason = review_author.reply(conn, current["experiment_id"], item)
        action = "respond"
    conn.execute(
        """INSERT INTO research_review_responses
           (id,review_id,objection_id,actor,action,reason,evidence_json,created_at) VALUES(?,?,?,?,?,?,?,?)""",
        (repo.new_id(), target, item["id"], actor, action, reason,
         repo.encode(command.evidence_ids), now),
    )
    repo.event(conn, review["mission_id"], command.action, now, actor=OPERATOR, command_id=command.command_id,
               reason=command.reason, payload={"objection_id": item["id"], "evidence_ids": command.evidence_ids,
                                               "reply_by": actor})


def execute(target: str, command: protocol.ReviewCommand | protocol.ResponseCommand) -> dict:
    response = isinstance(command, protocol.ResponseCommand)
    digest = repo.digest({"target": target, "command": command.model_dump()})
    with get_db() as conn:
        conn.execute("BEGIN")
        exp = _experiment(conn, target, response=response)
        checked = review_sources.check(conn, exp)
        checked_plan = checked if policy.phase2_enabled() else None
    with get_db_immediate() as conn:
        exp = _experiment(conn, target, response=response)
        prior = conn.execute(
            """SELECT * FROM research_review_commands WHERE experiment_id=? AND actor=? AND command_id=?""",
            (exp["id"], OPERATOR, command.command_id),
        ).fetchone()
        if prior:
            if digest != prior["request_digest"]:
                raise MissionError("This review command ID already belongs to a different decision.")
            return json.loads(prior["response_json"])
        issue = checked.issue(conn, exp)
        current = review_state.project(conn, exp, issue=issue)
        if current["version"] != command.expected_version:
            raise MissionError("The review changed. Read the latest evidence before deciding.", current=current)
        now = policy.now()
        if command.action not in ("cancel", "reconcile") and not issue and checked.issue(conn, exp):
            raise MissionError("The source changed before the decision. Read the latest evidence.")
        if isinstance(command, protocol.ResponseCommand):
            _respond(conn, target, current, command, now)
        else:
            _decide(conn, current, command, now, checked_plan)
        result = review_state.project(conn, exp, issue=checked.issue(conn, exp))
        conn.execute(
            """INSERT INTO research_review_commands
               (experiment_id,command_id,actor,action,expected_version,request_digest,response_json,reason,created_at)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (exp["id"], command.command_id, OPERATOR, command.action, command.expected_version,
             digest, repo.encode(result), command.reason, now),
        )
        return result
