"""Tie an isolated research command to its actual grant and worker in one writer."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import json
import sqlite3

from forven.research_missions import (
    assignments, creation_owner, ledger, lifecycle, policy, portfolio, repository as repo, research_policy,
)
from forven.research_missions.models import Blocked, MissionError, OPERATOR, SettingsStudy

CURRENT = """
    SELECT d.*,e.version,e.state,e.reason,e.created_at AS changed_at,x.mission_id
    FROM research_decisions d JOIN research_decision_events e ON e.decision_id=d.id
    LEFT JOIN research_mandates x ON x.decision_id=d.id
    WHERE e.version=(SELECT MAX(version) FROM research_decision_events WHERE decision_id=d.id)
"""
_WEEK_RETRIES = 3
_WAITING = "Waiting for a fresh paper week."
_STOPPING = "Stop requested. Waiting for the worker to acknowledge before releasing its slot."
_DISPUTE = "Stop requested. Reconcile the conflicting receipts before releasing this assignment."
_INCOMPLETE = "Settlement is incomplete. The assignment remains reserved. Check the mission and its receipts."


def event(conn: sqlite3.Connection, decision_id: str, state: str, reason: str) -> None:
    conn.execute("""
        INSERT INTO research_decision_events(decision_id,version,state,reason,created_at)
        SELECT ?,COALESCE(MAX(version),0)+1,?,?,? FROM research_decision_events WHERE decision_id=?
    """, (decision_id, state, reason, policy.now(), decision_id))


def check(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    current = research_policy.require(conn, row["policy_version"], mode=row["mode"], scope=row["scope"],
                                      source_at=row["source_at"])
    if row["grant_id"] != current["grant_id"] or row["policy_digest"] != current["digest"]:
        raise MissionError("The authority for this decision changed.")
    if row["scope"] in ("btc_overlap", "btc_range_gap"):
        parent = conn.execute(CURRENT + " AND d.id=?", (row["source_id"],)).fetchone()
        if not parent or parent["scope"] != "paper_gap" or parent["state"] != "completed" or (
            parent["policy_digest"] != row["policy_digest"] or parent["grant_id"] != row["grant_id"]
        ):
            raise MissionError("The original paper decision is no longer available.")
        proof = conn.execute("""SELECT f.observation_id FROM research_proposal_outcomes f
                             WHERE f.mission_id=? AND f.outcome='persisted'""", (parent["mission_id"],)).fetchone()
        if not proof or repo.digest([row["scope"] + "_v1", parent["id"], parent["evidence_digest"], proof[0],
                                     row["rule_digest"]]) != row["evidence_digest"]:
            raise MissionError("The paper evidence changed.")
    if row["scope"] == "queue_replay":
        from forven.research_missions import shadow_backlog

        expected = json.loads(row["content_json"]).get("queue_baseline")
        if not expected or expected != shadow_backlog.baseline(conn):
            raise MissionError("The creation queue configuration changed. Review the original delay.")
    if row["scope"] != "paper_gap":
        owner = creation_owner.status(conn)
        if owner["version"] != json.loads(row["content_json"])["owner_version"]:
            raise MissionError("Creation ownership changed. Review the prior decision.")
        if owner["owner"] == "missions":
            creation_owner.require_current(conn, version=owner["version"], policy_version=row["policy_version"])
    return current


def authorize(conn: sqlite3.Connection, mission_id: str, *, task_id: int | None = None, assigning: bool = False) -> None:
    """Existing leases call this before claim, compute, reservation, send and publication."""
    try:
        row = conn.execute(CURRENT + " AND x.mission_id=?", (mission_id,)).fetchone()
        mission = repo.get(conn, mission_id)
        if (not row or row["mode"] != mission["initiator"] or row["rule_digest"] != mission["rule_digest"]
                or row["state"] != ("accepted" if assigning else "dispatched")):
            raise MissionError("This research command has no current mandate.")
        check(conn, row)
        if not conn.execute("""SELECT 1 FROM research_grant_usage WHERE decision_id=? AND version=?
                           AND released_at IS NULL AND scope=?""",
                            (row["id"], row["policy_version"], row["scope"])).fetchone():
            raise MissionError("The research allowance is unavailable.")
        if not assigning:
            owner = assignments.recheck(conn, row["id"])
            if (owner["mission_id"] != mission_id or owner["task_id"] != task_id
                    or owner["evidence_digest"] != row["evidence_digest"] or owner["grant_id"] != row["grant_id"]):
                raise MissionError("The original research assignment changed.")
    except MissionError as exc:
        raise Blocked("mandate", str(exc)) from exc


def _comparison(conn: sqlite3.Connection, row: sqlite3.Row, now: str, expiry: str) -> str:
    identity = repo.new_id()
    setting = row["scope"] == "queue_replay"
    local = row["scope"] in ("btc_overlap", "btc_range_gap")
    due = (datetime.fromisoformat(now) + timedelta(hours=2)).isoformat(timespec="microseconds")
    question = ("Would increasing the creation limit from two to four reduce waiting in the fixed queue replay?"
                if setting else "Does a volume filter improve the BTC/USDT 4h pullback on local data?"
                if local else "Does a volume filter improve the BTC/USDT 4h pullback on the synthetic control?")
    conn.execute("""
        INSERT INTO research_missions(id,objective,origin,owner,state,version,market,timeframe,source,rule_digest,
            max_experiments,max_tokens,max_cost_microusd,deadline,created_at,updated_at,initiator)
        VALUES(?,?,'operator',?,'draft',1,?,?,?,?,1,?,0,?,?,?,?)
    """, (identity, question, OPERATOR, "" if setting else "BTC/USDT", "" if setting else "4h",
          "local" if local else "synthetic", row["rule_digest"],
          ledger.FIXTURE_TOKENS, min(due, expiry), now, now, row["mode"]))
    conn.execute("""INSERT INTO research_studies(mission_id,schema_version,subject,study_json) VALUES(?,2,?,?)""",
                 (identity, "setting" if setting else "strategy", repo.encode(SettingsStudy().model_dump()) if setting else None))
    repo.event(conn, identity, "create", now, actor=row["mode"], command_id=row["id"],
               payload={"decision": row["id"], "evidence_digest": row["evidence_digest"]})
    return identity


def dispatch(conn: sqlite3.Connection, row: sqlite3.Row, *, cache: dict[str, dict] | None = None) -> None:
    """Grant debit, source link, queue admission and assignment either all commit or all roll back."""
    current = check(conn, row)
    if row["state"] != "accepted" or row["mission_id"] or not row["created_at"] <= policy.now() < row["expires_at"]:
        raise MissionError("This decision is no longer available for admission.")
    if not research_policy.reserve(conn, row["policy_version"], mode=row["mode"], scope=row["scope"],
                                   source_at=row["source_at"], decision_id=row["id"]):
        raise MissionError("This decision already consumed an allowance.")
    now = policy.now()
    paper = row["scope"] == "paper_gap"
    if paper:
        proposal = portfolio._get(conn, row["source_id"])
        if (proposal["state"] != "open" or proposal["version"] != row["source_version"]
                or proposal["evidence_digest"] != row["evidence_digest"]):
            raise MissionError("Review the current proposal before starting.")
        if portfolio._day(now, 8) >= current["grant"]["expires_at"]:
            raise MissionError("The grant ends before a complete forward week can be observed.")
        key = portfolio._draft(conn, proposal, now, actor=row["mode"])
        portfolio._record(conn, {**dict(proposal), "state": "drafted", "version": proposal["version"] + 1,
                                 "created_at": now, "mission_id": key})
    else:
        key = _comparison(conn, row, now, current["grant"]["expires_at"])
    conn.execute("INSERT INTO research_mandates(mission_id,decision_id,created_at) VALUES(?,?,?)", (key, row["id"], now))
    mission = repo.get(conn, key)
    details = {}
    if paper:
        portfolio.apply_mission(conn, mission, "start", now, row["id"], None, actor=row["mode"], cache=cache)
    else:
        exp = lifecycle.plan(conn, mission, now)
        details = lifecycle.enqueue(conn, mission, exp, now)
        conn.execute("UPDATE agent_tasks SET brain_decision_id=? WHERE id=?", (row["brain_id"], details["task_id"]))
        repo.change(conn, mission, "active", "start", now, actor=row["mode"], command_id=row["id"], payload=details)
    assignments.assign(conn, row["id"], "research" if paper else "comparison",
                       evidence_digest=row["evidence_digest"], policy_version=row["policy_version"],
                       grant_id=row["grant_id"], mission_id=key, task_id=details.get("task_id"),
                       attempt_id=details.get("attempt_id"))
    event(conn, row["id"], "dispatched", _WAITING if paper else "One comparison queued.")
    authorize(conn, key, task_id=details.get("task_id"))
    conn.execute("UPDATE brain_decisions SET action_taken=? WHERE id=?",
                 (repo.encode({"mission_id": key, "task_id": details.get("task_id")}), row["brain_id"]))


@dataclass(frozen=True)
class PreparedWeeks:
    """Measurements can only cross the read-to-write boundary on this same, unchanged connection."""

    connection: sqlite3.Connection
    version: int
    cache: dict[str, dict]
    checks: dict[str, str]


def prepare(conn: sqlite3.Connection, cache: dict[str, dict] | None = None) -> PreparedWeeks:
    """Verify active baselines before taking a writer. Never move a frozen cutoff after an outage."""
    if not conn.in_transaction:
        raise RuntimeError("Paper verification requires a read transaction.")
    prepared = PreparedWeeks(conn, conn.execute("PRAGMA data_version").fetchone()[0], cache if cache is not None else {}, {})
    rows = conn.execute(CURRENT + """ AND e.state='dispatched' AND d.scope='paper_gap'
                        ORDER BY d.sequence LIMIT 100""").fetchall()
    for row in rows:
        key = row["mission_id"]
        mission = repo.get(conn, key)
        if mission["state"] != "active" or mission["deadline"] <= policy.now():
            continue
        try:
            authorize(conn, key)
            portfolio._require(proposals=True)
            proposal = portfolio._proposal_for(conn, mission)
            portfolio._verify(conn, proposal, prepared.cache)
            end = portfolio._due(conn, key)
            if not end:
                raise MissionError("The frozen paper cutoff is missing.")
            if end > policy.now():
                prepared.checks[key] = "waiting"
                continue
            if end not in prepared.cache:
                prepared.cache[end] = portfolio._measure(conn, end)
            prepared.checks[key] = "ready"
        except Blocked:
            # Recheck authority under the writer even if the read saw a stop.
            continue
        except portfolio._RevisedObservation:
            prepared.checks[key] = "revised"
        except MissionError as exc:
            prepared.checks[key] = "retry" if exc.status in (408, 423, 503) else "unverified"
        except sqlite3.OperationalError:
            prepared.checks[key] = "retry"
    return prepared


def _week(conn: sqlite3.Connection, row: sqlite3.Row, mission: sqlite3.Row, prepared: PreparedWeeks) -> None:
    key = mission["id"]
    check = prepared.checks.get(key)
    now = policy.now()
    if check == "ready":
        portfolio.apply_mission(conn, mission, "close", now, row["id"], None, actor=row["mode"], cache=prepared.cache)
        authorize(conn, key)
        return
    if check == "revised":
        lifecycle.block(conn, mission, now, Blocked("stale", "The original paper baseline was revised. No outcome was saved."))
        return
    if check == "unverified":
        lifecycle.block(conn, mission, now, Blocked("unverified", "The frozen paper evidence could not be verified."))
        return
    if check == "retry":
        # Keep the same debit and assignment. Pre-cutoff checks cannot exhaust
        # the retry allowance for the first full week after the start.
        end = portfolio._due(conn, key)
        if not end:
            return
        reason = "Paper data is unavailable. The next check will retry this baseline. You can cancel."
        action = "paper_unavailable"
        if now >= end:
            retries = conn.execute("""SELECT COUNT(*) FROM research_events
                WHERE mission_id=? AND action='paper_retry'""", (key,)).fetchone()[0]
            if retries >= _WEEK_RETRIES:
                lifecycle.block(conn, mission, now, Blocked(
                    "paper_unavailable", "Paper data remained unavailable through all retries. No outcome was saved."))
                return
            action = "paper_retry"
            reason = (f"Paper data is unavailable. Retry {retries + 1} of {_WEEK_RETRIES} on the next authorized "
                      f"check uses the same week ending {end[:10]} UTC. You can cancel.")
    elif check == "waiting" and mission["reason"]:
        reason, action = _WAITING, "paper_available"
    else:
        return
    if reason != row["reason"]:
        repo.change(conn, mission, "active", action, now, actor=row["mode"], reason=reason, summary=mission["summary"])
        event(conn, row["id"], "dispatched", reason)


def _settle_one(conn: sqlite3.Connection, row: sqlite3.Row, prepared: PreparedWeeks | None) -> None:
    key = row["mission_id"]
    mission = repo.get(conn, key)
    attempt = repo.current_attempt(conn, key)
    if mission["state"] == "active" and mission["deadline"] <= policy.now():
        lifecycle.expire(conn, mission, policy.now())
    elif mission["state"] == "active":
        try:
            authorize(conn, key, task_id=attempt["task_id"] if attempt else None)
        except Blocked as exc:
            lifecycle.end(conn, mission, "cancelled", "cancel", policy.now(), reason=str(exc), actor=row["mode"])
        else:
            if prepared is None or row["scope"] != "paper_gap":
                return
            _week(conn, row, mission, prepared)
    mission = repo.get(conn, key)
    pending = repo.current_attempt(conn, key)
    if pending and pending["status"] in ("running", "stopping", "queued"):
        if (pending["status"] == "stopping" and pending["lease_until"]
                and pending["lease_until"] <= policy.now() and mission["state"] != "active"):
            # A disputed release must roll back both journals without undoing
            # the stop request, closing the assignment or crediting capacity.
            conn.execute("SAVEPOINT stop_ack")
            try:
                lifecycle.acknowledge(conn, mission, pending, policy.now())
            except (Blocked, MissionError):
                conn.execute("ROLLBACK TO stop_ack")
                if row["reason"] != _DISPUTE:
                    event(conn, row["id"], "dispatched", _DISPUTE)
                return
            finally:
                conn.execute("RELEASE stop_ack")
        else:
            if pending["status"] == "stopping" and row["reason"] not in (_STOPPING, _DISPUTE):
                event(conn, row["id"], "dispatched", _STOPPING)
            return
    if mission["state"] == "active":
        return
    experiment = repo.latest(conn, key)
    if mission["state"] == "completed" and (
        (experiment and experiment["report_json"] and experiment["consumed_at"])
        or conn.execute("SELECT 1 FROM research_proposal_outcomes WHERE mission_id=?", (key,)).fetchone()
    ):
        state, reason = "completed", "The observation finished. Review the evidence and its limitations."
    elif mission["state"] in ("cancelled", "paused", "expired"):
        state, reason = "stopped", "Work stopped. No further effects are authorized."
    elif row["scope"] == "paper_gap":
        state, reason = "held", mission["reason"] or "Review the frozen paper evidence."
    else:
        state, reason = "held", "Review the mission and reconcile any incomplete receipts."
    event(conn, row["id"], state, reason)
    assignments.finish(conn, row["id"])
    research_policy.release(conn, row["id"])


def settle(
    conn: sqlite3.Connection, *, finish_week: bool = False, prepared: PreparedWeeks | None = None,
    mission_id: str | None = None,
) -> None:
    """Isolate each delegated assignment. Keep a running lease occupied until its stop is acknowledged."""
    if prepared is not None and prepared.checks and (
        prepared.connection is not conn or prepared.version != conn.execute("PRAGMA data_version").fetchone()[0]
    ):
        raise MissionError("The profile changed while checking the paper weeks. Check again.")
    if mission_id:
        # A held comparison can still be cancelled by its operator. Keep the
        # earlier hold in history and leave any billing dispute untouched.
        rows = conn.execute(CURRENT + """ AND x.mission_id=? AND (e.state='dispatched' OR (
            e.state='held' AND EXISTS (SELECT 1 FROM research_missions m WHERE m.id=x.mission_id
                AND m.state IN ('cancelled','expired'))))""", (mission_id,)).fetchall()
    else:
        rows = conn.execute(CURRENT + " AND e.state='dispatched' ORDER BY d.sequence LIMIT 100").fetchall()
    for row in rows:
        conn.execute("SAVEPOINT settle_assignment")
        try:
            _settle_one(conn, row, prepared if finish_week else None)
        except (Blocked, MissionError):
            conn.execute("ROLLBACK TO settle_assignment")
            if mission_id:
                raise
            if row["reason"] != _INCOMPLETE:
                event(conn, row["id"], "dispatched", _INCOMPLETE)
        finally:
            conn.execute("RELEASE settle_assignment")
