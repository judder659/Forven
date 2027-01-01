"""Canonical serialization and mission lookup shared by billing, outbox and commands."""

import hashlib
import json
import sqlite3

from forven.research_missions.models import MissionError, OPERATOR


MISSIONS = """SELECT m.*, COALESCE(s.schema_version,1) AS schema_version,
                     COALESCE(s.subject,'strategy') AS subject, s.study_json
              FROM research_missions m LEFT JOIN research_studies s ON m.id=s.mission_id """


def encode(value: object) -> str:
    return json.dumps(value, allow_nan=False, sort_keys=True, separators=(",", ":"))


def digest(value: object) -> str:
    return hashlib.sha256(encode(value).encode()).hexdigest()


def get(conn: sqlite3.Connection, mission_id: str) -> sqlite3.Row:
    row = conn.execute(
        MISSIONS + "WHERE m.id=? AND m.owner=?", (mission_id, OPERATOR),
    ).fetchone()
    if row is None:
        raise MissionError("Mission not found in this profile.", 404)
    return row
