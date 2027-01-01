"""Read commissioned idea provenance without loading coordinator or review services."""

from __future__ import annotations

from collections.abc import Callable
import json
import sqlite3

from forven.research_missions.journal import digest

_CHANGED = "The original research idea or its assignment changed. Stop and reconcile the developer task."
_mainnet_verifier: Callable[[sqlite3.Connection, sqlite3.Row, dict], None] | None = None


def register_mainnet_verifier(verifier: Callable[[sqlite3.Connection, sqlite3.Row, dict], None]) -> None:
    """Bind full mainnet commission verification from runtime/service startup without an import cycle."""
    global _mainnet_verifier
    _mainnet_verifier = verifier


def _autonomous(conn: sqlite3.Connection, task: sqlite3.Row, *, active: bool) -> dict | None:
    record = conn.execute(
        "SELECT * FROM research_mainnet_commissions WHERE task_id=?", (task["id"],),
    ).fetchone()
    if not record:
        return None
    try:
        receipt = json.loads(record["receipt_json"])
        if (digest(receipt) != record["receipt_digest"] or receipt["trials"] != 2
                or task["created_at"] != record["task_created"]
                or any(receipt[k] != record[k] for k in (
                    "grant_id", "task_id", "task_created", "study_digest", "command_id",
                ))):
            raise ValueError(_CHANGED)
        if active:
            if _mainnet_verifier is None:
                raise ValueError(_CHANGED)
            _mainnet_verifier(conn, task, receipt)
        return receipt
    except (TypeError, KeyError, ValueError, RecursionError) as exc:
        raise ValueError(_CHANGED) from exc


def lookup(conn: sqlite3.Connection, task: sqlite3.Row | None, *, active: bool = False) -> dict | None:
    """Task text and operator-chosen submission IDs alone cannot establish provenance."""
    if not task:
        return None
    record = conn.execute("""
        SELECT c.response_json,c.request_digest,c.mission_id,c.target,i.rejection,i.request_digest AS idea_digest,
               i.submission_id FROM research_commands c LEFT JOIN idea_submissions i
          ON i.submission_id='research:'||c.target AND i.task_id=?
        WHERE c.actor='operator' AND c.operation='commission' AND c.command_id=c.target
          AND json_extract(c.response_json,'$.task_id')=?
    """, (task["id"], task["id"])).fetchone()
    if not record:
        return _autonomous(conn, task, active=active)
    try:
        receipt = json.loads(record["response_json"])
        if (receipt["task_id"] != task["id"] or receipt["task_created"] != task["created_at"] or record["rejection"]
                or receipt["idea_digest"] != record["idea_digest"] or receipt["digest"] != record["request_digest"]
                or receipt["trials"] != 2):
            raise ValueError(_CHANGED)
        if active:
            data = json.loads(task["input_data"])
            if (task["type"] != "generate_strategies" or task["source"] != "user"
                    or task["agent_id"] != "strategy-developer" or data["origin_mode"] != "operator_idea"
                    or data["submission_id"] != record["submission_id"]
                    or digest({"idea": data["operator_idea"], "url": ""}) != record["idea_digest"]
                    or conn.execute("""
                        SELECT 1 FROM research_findings f JOIN research_finding_corrections c ON c.finding_id=f.id
                        WHERE f.experiment_id=?
                    """, (receipt["experiment_id"],)).fetchone()
                    or not conn.execute("""
                        SELECT 1 FROM research_worker_identities w JOIN agents a ON a.id=w.agent_id
                        WHERE a.id=? AND a.enabled=1 AND w.identity=? AND w.revision=?
                    """, (task["agent_id"], *receipt["developer"])).fetchone()):
                raise ValueError(_CHANGED)
        return {**receipt, "mission_id": record["mission_id"], "decision_id": record["target"]}
    except (TypeError, KeyError, ValueError, RecursionError) as exc:
        raise ValueError(_CHANGED) from exc


def require_rule(candidate: sqlite3.Row, record: dict) -> None:
    """Run on the stored registration inside its own transaction."""
    try:
        params = json.loads(candidate["params"])
        if (candidate["type"] == candidate["runtime_type"] == "rule_engine"
                and candidate["timeframe"] == "4h" and candidate["symbol"] in {"BTC", "BTC/USDT"}
                and not candidate["parent_strategy_id"] and isinstance(params, dict)
                and params.pop("_asset", "BTC") in {"BTC", "BTC/USDT"} and digest(params) == record["parameters"]):
            return
    except (TypeError, KeyError, ValueError, RecursionError):
        pass
    raise ValueError("Register only the exact filtered BTC/USDT 4h rule from the reviewed comparison.")


def register(conn: sqlite3.Connection, task: sqlite3.Row, candidate: sqlite3.Row, *, observed_end: str) -> None:
    """Bind the historical exposure before any automatic Quick Screen can start."""
    study = lookup(conn, task, active=True)
    if not study:
        return
    require_rule(candidate, study)
    reference = {"strategy_created": candidate["created_at"], "origin": candidate["origin_task_id"],
                 "task_id": task["id"], "task_created": task["created_at"], "end": observed_end, "trials": study["trials"]}
    if "grant_id" in study:
        conn.execute("""
            INSERT INTO research_mainnet_registrations(command_id,strategy_id,receipt_json,receipt_digest)
            VALUES(?,?,?,?)
        """, (study["command_id"], candidate["id"], json.dumps(reference), digest(reference)))
        return
    conn.execute("""
        INSERT INTO research_commands(actor,operation,target,command_id,mission_id,request_digest,
                                       expected_version,response_json,created_at)
        VALUES('strategy-developer','commission_registration',?,?,?,?,1,?,?)
    """, (candidate["id"], study["decision_id"], study["mission_id"], digest(reference),
          json.dumps(reference), candidate["created_at"]))


def registered(conn: sqlite3.Connection, strategy_id: str | None) -> dict | None:
    """A new strategy or developer reusing a display ID cannot inherit the original paper study."""
    if not strategy_id:
        return None
    rows = conn.execute("""
        SELECT c.request_digest,c.response_json FROM research_commands c JOIN strategies s ON s.id=c.target
        WHERE c.actor='strategy-developer' AND c.operation='commission_registration' AND c.target=?
          AND json_extract(c.response_json,'$.strategy_created')=s.created_at
          AND json_extract(c.response_json,'$.origin')=s.origin_task_id
        UNION ALL
        SELECT r.receipt_digest,r.receipt_json FROM research_mainnet_registrations r JOIN strategies s ON s.id=r.strategy_id
        WHERE r.strategy_id=? AND json_extract(r.receipt_json,'$.strategy_created')=s.created_at
          AND json_extract(r.receipt_json,'$.origin')=s.origin_task_id LIMIT 2
    """, (strategy_id, strategy_id)).fetchall()
    if not rows:
        return None
    data = json.loads(rows[0]["response_json"])
    if len(rows) != 1 or digest(data) != rows[0]["request_digest"] or data.get("trials") != 2:
        raise ValueError(_CHANGED)
    return data
