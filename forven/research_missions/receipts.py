"""Immutable, profile-scoped operator receipts shared by command transactions."""

import json
import sqlite3

from forven.research_missions import queries, repository as repo
from forven.research_missions.models import MissionError, OPERATOR


def replay(
    conn: sqlite3.Connection, operation: str, target: str, key: str, digest: str,
) -> dict | None:
    receipt = conn.execute(
        """SELECT mission_id,request_digest,response_json FROM research_commands
           WHERE actor=? AND operation=? AND target=? AND command_id=?""", (OPERATOR, operation, target, key),
    ).fetchone()
    if not receipt:
        return None
    mission = repo.get(conn, receipt["mission_id"])
    if receipt["request_digest"] != digest:
        raise MissionError("This command ID was already used with a different request.",
                           current=queries.project(conn, mission))
    return json.loads(receipt["response_json"])


def record(
    conn: sqlite3.Connection, operation: str, target: str, key: str, digest: str,
    mission_id: str, version: int, timestamp: str,
) -> dict:
    response = queries.project(conn, repo.get(conn, mission_id))
    conn.execute(
        """INSERT INTO research_commands
           (actor,operation,target,command_id,mission_id,request_digest,expected_version,response_json,created_at)
           VALUES(?,?,?,?,?,?,?,?,?)""",
        (OPERATOR, operation, target, key, mission_id, digest, version, repo.encode(response), timestamp),
    )
    return response
