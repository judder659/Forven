"""Small connection-aware operations shared by commands, worker and projections."""

from __future__ import annotations

import json
import sqlite3
from typing import Any
from uuid import uuid4

from forven.research_missions import events, policy
from forven.research_missions.journal import MISSIONS as MISSIONS, digest as digest, encode, get
from forven.research_missions.models import MissionError, TERMINAL


def new_id() -> str:
    return uuid4().hex


def latest(conn: sqlite3.Connection, mission_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM research_experiments WHERE mission_id=? ORDER BY revision DESC LIMIT 1", (mission_id,),
    ).fetchone()


def current_attempt(conn: sqlite3.Connection, mission_id: str) -> sqlite3.Row | None:
    return conn.execute(
        """SELECT * FROM research_attempts WHERE mission_id=?
           AND status IN ('queued','running','stopping','paused')""", (mission_id,),
    ).fetchone()


def public_mission(conn: sqlite3.Connection, mission_id: str) -> sqlite3.Row:
    mission = get(conn, mission_id)
    if mission["subject"] == "review":
        # A linked budget can only be operated through its parent review.
        raise MissionError("Mission not found in this profile.", 404)
    return mission


def scope(mission: sqlite3.Row) -> dict[str, Any]:
    result = {key: mission[key] for key in (
        "objective", "market", "timeframe", "source", "rule_digest", "strategy_id", "candidate_digest",
    )}
    if mission["schema_version"] == 2:
        result.update(schema_version=2, subject=mission["subject"])
        if mission["subject"] == "setting":
            result.update(market=None, timeframe=None, study=json.loads(mission["study_json"]))
    return result


def event(
    conn: sqlite3.Connection, mission_id: str, action: str, timestamp: str, *,
    actor: str = "worker", command_id: str | None = None, prior: str | None = None,
    reason: str | None = None, payload: dict[str, Any] | None = None,
) -> None:
    events.record(conn, mission_id, action, timestamp, actor=actor, command_id=command_id, prior=prior,
                  reason=reason, payload=payload, shadow_enabled=policy.shadow_enabled)


def capture(conn: sqlite3.Connection, source: str, inserted: sqlite3.Cursor) -> None:
    """Capture only a new insert. A no-op conflict leaves lastrowid unchanged."""
    if inserted.rowcount and policy.shadow_enabled():
        events.capture(conn, source, inserted.lastrowid)


def change(
    conn: sqlite3.Connection, mission: sqlite3.Row, state: str, action: str, timestamp: str, *,
    reason: str | None = None, summary: str | None = None, command_id: str | None = None,
    payload: dict[str, Any] | None = None, actor: str = "worker",
) -> None:
    """No transition can resurrect a terminal run or race a changed version."""
    if mission["state"] in TERMINAL:
        raise MissionError("This mission has already ended.")
    changed = conn.execute(
        """UPDATE research_missions SET state=?,version=version+1,reason=?,stop_reason=?,summary=?,updated_at=?
           WHERE id=? AND version=? AND state=?""",
        (state, reason, reason if state in TERMINAL else None, summary, timestamp,
         mission["id"], mission["version"], mission["state"]),
    ).rowcount
    if changed != 1:
        raise MissionError("Mission changed. Refresh before deciding.")
    event(conn, mission["id"], action, timestamp, prior=mission["state"], reason=reason,
          actor=actor, command_id=command_id, payload=payload)


def evidence(
    conn: sqlite3.Connection, experiment: sqlite3.Row, attempt_id: str, kind: str,
    reference: str, timestamp: str, *, measurement: dict | None = None,
) -> None:
    """Replay an exact local receipt. A different observation may not replace it."""
    value = encode(measurement) if measurement is not None else None
    prior = conn.execute(
        "SELECT measurement_json FROM research_evidence WHERE experiment_id=? AND kind=? AND reference=?",
        (experiment["id"], kind, reference),
    ).fetchone()
    if prior:
        if prior["measurement_json"] != value:
            raise MissionError("The existing evidence conflicts with this observation.")
        return
    conn.execute(
        """INSERT INTO research_evidence(id,mission_id,experiment_id,attempt_id,kind,reference,
               scope_digest,as_of,visibility,measurement_json) VALUES(?,?,?,?,?,?,?,?,'operator',?)""",
        (new_id(), experiment["mission_id"], experiment["id"], attempt_id, kind, reference,
         experiment["scope_digest"], timestamp, value),
    )
