"""One optional, deterministic answer from the comparison's verified author.

The author here is the simulation service that produced the measurements.
No client can supply its identity, text, additional evidence or disposition.
"""

from __future__ import annotations

import json
import sqlite3

from forven.db import agent_task_is_retired
from forven.research_missions import dispatch
from forven.research_missions.models import Blocked, MissionError


def available(conn: sqlite3.Connection, exp: sqlite3.Row) -> bool:
    plan = json.loads(exp["plan_json"])
    if (plan["declaration"]["author"] != dispatch.AGENT or exp["state"] != "closed"
            or agent_task_is_retired(conn, dispatch.AGENT, dispatch.TASK_TYPE)):
        return False
    try:
        dispatch.check_history(conn, exp["mission_id"])
    except Blocked:
        return False
    return conn.execute(
        """SELECT COUNT(*) FROM research_attempts a
           JOIN agents owner ON owner.id=a.role AND owner.enabled=1
           WHERE a.mission_id=? AND a.experiment_id=? AND a.role=? AND a.status='completed'""",
        (exp["mission_id"], exp["id"], dispatch.AGENT),
    ).fetchone()[0] == 1


def _measurement(row: dict) -> str:
    if row["status"] == "unavailable":
        return f"{row['code'].replace('_', ' ').capitalize()} is unavailable. {row['message']}"
    if row["value"] is None:
        return row["message"]
    unit = row.get("unit") or ""
    limit = "" if row["threshold"] is None else f" against a threshold of {row['threshold']}"
    return f"{row['code'].replace('_', ' ').capitalize()} measured {row['value']} {unit}{limit}."


def _answer(packet: dict, item: dict) -> str:
    rows = {row["code"]: row for row in packet["diagnostics"]}
    ids = item["evidence_ids"]
    selected = [row for row in packet["evidence"] if row["id"] in ids]
    if len(selected) != len(ids) or not selected:
        raise MissionError("The cited measurements are unavailable.")
    row = rows.get(item.get("code"))
    if row and row["evidence_ids"] != ids:
        raise MissionError("The measurement and objection do not agree.")
    context = _measurement(row) if row else ""
    if packet["subject"] == "setting":
        # Only quote aggregate checks backed by this objection's own evidence.
        measures = [_measurement(rows[code]) for code in ("throughput", "confirmation")
                    if rows[code] != row and set(rows[code]["evidence_ids"]) <= set(ids)]
        evidence = " ".join(measures)
        limit = "Only these simulated queues were measured. There is no observed effect on a real worker."
    else:
        groups = []
        for scenario, label in (("normal", "Normal costs"), ("double_cost", "Doubled costs")):
            legs = []
            for leg in selected:
                if leg["scenario"] == scenario:
                    later = leg["later"]
                    net = "unavailable" if later["net_pct"] is None else f"{later['net_pct']:+.3f}%"
                    legs.append(f"{leg['leg']} {net}, {later['trades']} closed, {later['marked_open']} open")
            if legs:
                groups.append(f"{label} ({' and '.join(legs)}).")
        evidence = "Later period. " + " ".join(groups)
        limit = "Open positions count toward net return only."
    text = " ".join(part for part in ("Automated evidence readback.", context, evidence, limit) if part)
    if len(text) > 500:
        raise MissionError("The evidence readback exceeds the response limit.")
    return text


def reply(conn: sqlite3.Connection, experiment_id: str, item: dict) -> tuple[str, str]:
    """Only after a saved first review and a current, revalidated evidence snapshot."""
    exp = conn.execute("SELECT * FROM research_experiments WHERE id=?", (experiment_id,)).fetchone()
    if not exp or not available(conn, exp):
        raise MissionError("The original author or assignment is unavailable.")
    snapshot = conn.execute(
        "SELECT packet_json FROM research_assessments WHERE experiment_id=?", (experiment_id,),
    ).fetchone()
    return dispatch.AGENT, _answer(json.loads(snapshot[0]), item)
