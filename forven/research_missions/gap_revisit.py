"""One fresh verification of a materially improved, previously audited market read."""

from __future__ import annotations

import json
import sqlite3
import time

from forven.research_missions import brain_feedback as feedback


def due(conn: sqlite3.Connection) -> sqlite3.Row | None:
    # Keep a bounded lane for old operator holds. The ordinary queue may have thousands of new requests.
    return conn.execute(
        """
        SELECT g.*,k.value AS saved FROM data_gaps g JOIN kv k ON k.key='brain:gap_resolution:'||g.id
        WHERE CASE WHEN json_valid(k.value) THEN
          json_extract(k.value,'$.status')='operator' AND json_extract(k.value,'$.version')=g.updated_at
          AND json_extract(k.value,'$.child_id') IS NOT NULL AND json_extract(k.value,'$.override') IS NULL
          AND json_extract(k.value,'$.recheck_of') IS NULL
          AND coalesce(json_extract(k.value,'$.watch_after'),0)<=?
          AND (json_extract(k.value,'$.source') LIKE 'aligned:%' OR json_extract(k.value,'$.source') LIKE 'series:%'
               OR (json_extract(k.value,'$.reason') LIKE 'The specialist reported a contradiction.%'
                   AND json_array_length(k.value,'$.plan.sources')>1
                   AND json_extract(k.value,'$.alternatives_checked') IS NULL))
        END ORDER BY coalesce(json_extract(k.value,'$.watch_ready'),0) DESC,
                     coalesce(json_extract(k.value,'$.watch_after'),0),g.priority_score DESC,g.id LIMIT 1
    """,
        (int(time.time()),),
    ).fetchone()


def previous(
    conn: sqlite3.Connection, row: sqlite3.Row, state: dict, *, alternative: bool = False
) -> dict | None:
    """Only standalone, intact evidence chains. Never revive a withdrawn assignment or an exclusion."""
    gid = row["id"]
    mid = state.get("child_id")
    if (
        not isinstance(mid, str)
        or not mid
        or state.get("recheck_of")
        or state.get("override")
        or state.get("version") != row["updated_at"]
        or (state.get("plan_remaining") and not state.get("stopped") and not alternative)
    ):
        return None
    for index in range(feedback.MAX_ROUNDS):
        link = feedback.parent(conn, mid)
        if (
            not link
            or link.get("gap_id") != gid
            or link["gap_version"] != row["updated_at"]
            or link.get("root_id") != gid
            or not feedback.current_parent(conn, mid, link)
        ):
            return None
        task = conn.execute(
            """
            SELECT m.state,m.task_id,t.status,t.display_id,t.agent_id,t.input_data,b.skeptic_status
            FROM brain_research_missions m JOIN agent_tasks t ON m.task_id=t.id AND m.assigned_agent=t.agent_id
            JOIN brain_mission_memory b ON b.mission_id=m.id AND b.verdict=m.state
            WHERE m.id=? AND t.dismissed_at IS NULL AND t.status IN ('done','reviewed','completed')
        """,
            (mid,),
        ).fetchone()
        if (
            not task
            or not index
            and (task["task_id"] != state.get("task_id") or link["gap_fingerprint"] != state.get("fingerprint"))
            or feedback._saved_object(task["input_data"]).get("brain_mission_id") != mid
            or feedback._saved_object(task["input_data"]).get("evidence_request") != link
        ):
            return None
        if alternative and (
            task["state"] != "contradicted"
            or link["mission_id"] != gid
            or link["round"] != 1
            or not link.get("revisit")
            or link.get("decision_id")
            or state.get("decision_id")
            or state.get("plan_version") != row["updated_at"]
            or not state.get("plan")
            or link.get("investigation") != state["plan"]
            or state.get("seen") != [link["gap_fingerprint"]]
            or conn.execute("SELECT 1 FROM kv WHERE key=?", (feedback.key(mid),)).fetchone()
        ):
            return None
        if task["state"] in {"completed", "inconclusive"}:
            reviews = feedback._reviews(conn, mid)
            prior = feedback._state(reviews[0], reviews[0]["feedback"]) if reviews else {}
            if (
                not prior.get("open")
                or prior.get("task_id")
                or not prior.get("decision_id")
                or prior.get("answer", {}).get("disposition") != "defer"
                or prior["answer"].get("gap_verdict") != "missing"
                or not index
                and (prior.get("child_id") or prior["decision_id"] != state.get("decision_id"))
            ):
                return None
        elif task["state"] not in {"blocked", "contradicted"} or task["skeptic_status"] != "not_applicable":
            return None
        prefix = json.dumps({"gap_id": gid, "fingerprint": link["gap_fingerprint"]})[:-1] + ","
        if not any(
            feedback._saved_object(args) == {"gap_id": gid} and (summary or "").startswith(prefix)
            for args, summary in conn.execute(
                """
            SELECT input_json,output_summary FROM task_audit_log
            WHERE task_id=? AND agent_id=? AND tool_name='inspect_gap_evidence'""",
                (task["display_id"], task["agent_id"]),
            )
        ):
            return None
        matched, proof = feedback._gap_read(conn, mid, task["task_id"], link)
        if not matched:
            return None
        if link["mission_id"] != gid:
            mid = link["mission_id"]
            continue
        source = link["answer"]["evidence_source"]
        if alternative:
            return link if proof else None
        if not source.startswith(("aligned:", "series:")):
            return None
        return {"source": source, "mid": mid, "task": task["task_id"], "proof": proof}
    return None


def improved(prior: dict, proof: dict) -> bool:
    """A new wrapper, regenerated digest or changed narrative alone is insufficient."""
    if proof["source"] != prior["source"] or not isinstance(proof["evidence"], dict):
        return False
    old = (prior["proof"] or {}).get("evidence", {})
    current = proof["evidence"]
    if current.get("window") not in {
        "requested inclusive dates",
        "requested bar count",
        "linked result window",
    }:
        return False
    markets = current.get("markets", [current])
    if not markets or not all(m.get("market") and m.get("source") for m in markets):
        return False
    if not old:
        return all(m.get("market_basis") and m.get("recorded_symbol") for m in markets)
    if (
        old.get("window") != current["window"]
        or old.get("end_exclusive") != current["end_exclusive"]
    ):
        return True
    if (old.get("first_open") or old.get("first")) != (
        current.get("first_open") or current.get("first")
    ):
        return True
    before = {m.get("pair"): m for m in old.get("markets", [old])}
    return any(
        m.get("market_basis")
        and not before.get(m["pair"], {}).get("market")
        or m.get("matched_bars", 0)
        > before.get(m["pair"], {}).get("matched_bars", m.get("bars", 0))
        for m in markets
    )
