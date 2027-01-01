"""An operator can commission one ordinary idea from verified paper evidence.

Preparation is read-only. The active observation-only reviewer can never release
a submission. Neither an autonomous grant nor a UI label supplies that authority.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import sqlite3
from typing import Literal

from pydantic import Field

from forven import db, strategy_creation
from forven.research_missions import (
    coordination, dispatch, findings, mandates, overlap_study, policy, portfolio,
    repository as repo, research_policy, retrieval, review_sources, shadow_readiness,
)
from forven.research_missions.models import Blocked, MissionError, OPERATOR, Request

_CHANGED = "The original paper study or local comparison changed. Review the evidence again."
_REVIEW = "A qualified independent review is required before submitting this idea."
_CONFLICT = "The original idea receipt could not be verified. Reconcile the existing task."


class Submit(Request):
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    confirm: Literal["SUBMIT_IDEA"]


@dataclass(frozen=True)
class _Offer:
    brief: dict
    idea: dict
    source: review_sources.CheckedSource
    experiment: sqlite3.Row


def _receipt(conn: sqlite3.Connection, row: sqlite3.Row, digest: str | None = None) -> int | None:
    """Only a matching operator command and canonical task receipt establish submission."""
    saved = conn.execute("""
        SELECT c.request_digest,c.response_json,i.task_id,i.request_digest AS idea_digest,i.rejection
          FROM research_commands c LEFT JOIN idea_submissions i ON i.submission_id='research:'||c.target
         WHERE c.operation='commission' AND c.actor=? AND c.target=? AND c.command_id=c.target AND c.mission_id=?
    """, (OPERATOR, row["id"], row["mission_id"])).fetchone()
    if saved is None:
        return None
    record = json.loads(saved["response_json"])
    if (not saved["task_id"] or saved["rejection"] or (digest is not None and digest != saved["request_digest"])
            or record.get("task_id") != saved["task_id"] or record.get("idea_digest") != saved["idea_digest"]
            or record.get("digest") != saved["request_digest"]):
        raise MissionError(_CONFLICT)
    return saved["task_id"]


def _developer(conn: sqlite3.Connection) -> tuple[str, int] | None:
    developer = strategy_creation.CREATION_AGENT_ID
    worker = conn.execute("""
        SELECT w.identity,w.revision FROM agents a JOIN research_worker_identities w ON w.agent_id=a.id
        WHERE a.id=? AND a.enabled=1
    """, (developer,)).fetchone()
    if not worker or db.agent_task_is_retired(conn, developer, strategy_creation.CREATION_TASK_TYPE):
        return None
    return worker[0], worker[1]


def _authorize(conn: sqlite3.Connection, row: sqlite3.Row, finding: dict) -> None:
    """Recheck the active grant and verified receipt chain before a separate operator action."""
    current = mandates.check(conn, row)
    now = policy.now()
    if not row["created_at"] <= now < row["expires_at"] or shadow_readiness._credential_store_present(conn):
        raise MissionError("The study expired or the isolated paper profile changed.")
    # findings.verify_source rebuilds the measurements, review, objections,
    # dispositions and usage. Both current review routes always supply holds.
    if not finding["review_id"] or finding["review_state"] != "reviewed" or finding["holds"] != []:
        raise MissionError(_REVIEW)
    if not _developer(conn):
        raise MissionError("The Strategy Developer is unavailable.")
    if strategy_creation.creation_task_counts(connection=conn)["in_flight"] >= strategy_creation.creation_settings()["max_in_flight"]:
        raise MissionError("All shared creation slots are occupied.")
    dispatch.check_history(conn, row["mission_id"])
    research_policy.check_delegated_receipts(conn)
    allowance = research_policy.allowance(conn, current, now)
    if not allowance or allowance["hold"]:
        raise MissionError("Reconcile usage before commissioning a strategy.")


def _prepare(
    conn: sqlite3.Connection, row: sqlite3.Row, cache: dict[str, dict],
    *, source: review_sources.CheckedSource | None = None, parent: str | None = None,
) -> _Offer:
    if (row["scope"] not in ("btc_overlap", "btc_range_gap") or row["state"] != "completed" or not row["mission_id"]
            or shadow_readiness._credential_store_present(conn)):
        raise MissionError(_CHANGED)
    mission = repo.public_mission(conn, row["mission_id"])
    exp = repo.latest(conn, mission["id"])
    if (mission["source"] != "local" or mission["subject"] != "strategy" or mission["state"] != "completed"
            or mission["initiator"] != row["mode"] or mission["strategy_id"] or mission["rule_digest"] != row["rule_digest"]
            or not exp or exp["conclusion"] != "supported_in_scope" or retrieval.has_correction(conn, exp["id"])):
        raise MissionError(_CHANGED)
    if parent is None:
        parent = overlap_study.verify_link(conn, row, cache)
    finding, checked = findings.verify_source(conn, exp, source=source)
    plan = json.loads(exp["plan_json"])
    report = json.loads(exp["report_json"])
    stress = report["measurements"]["double_cost"]
    brief = {
        "title": "BTC/USDT 4h pullback with a volume filter", "mechanism": plan["rule"],
        "control": plan["control"], "disproof": plan["disproof"], "cutoff": plan["cutoff"],
        "experiment_id": exp["id"], "parent_mission_id": parent, "evidence_ids": finding["evidence_ids"],
        "proposed_trades": report["proposed"]["trades"], "control_trades": report["control"]["trades"],
        "gain_pp": report["difference_pp"], "stressed_gain_pp": stress["difference_percentage_points"]["later"],
    }
    idea = {
        "text": "", "title": brief["title"], "mechanism": brief["mechanism"],
        "market_thesis": "High-volume entries may improve the pullback rule. Portfolio diversification remains untested.",
        "target_assets": [plan["market"]], "target_timeframes": [plan["timeframe"]],
        "notes": (
            f"Paper mission {parent}. Comparison {exp['id']}. Review {finding['review_id']}. "
            f"Selection cutoff {plan['cutoff']}. Control: {brief['control']} Disproof: {brief['disproof']} "
            f"Use these exact rule_engine parameters without tuning: {repo.encode(plan['params'])}"
        ),
    }
    digest = repo.digest([row["id"], row["version"], row["policy_digest"], row["evidence_digest"],
                          exp["plan_digest"], finding["evidence_digest"], _developer(conn), brief, idea])
    task_id = _receipt(conn, row)
    hold = None
    if task_id is None:
        try:
            _authorize(conn, row, finding)
        except (Blocked, MissionError) as exc:
            hold = str(exc)
    return _Offer({**brief, "digest": digest, "can_submit": task_id is None and hold is None,
                   "hold": hold, "task_id": task_id}, idea, checked, exp)


def annotate(conn: sqlite3.Connection, row: sqlite3.Row, view: dict, cache: dict[str, dict]) -> None:
    """Keep unsupported and superseded results out of the candidate presentation."""
    if row["scope"] not in ("btc_overlap", "btc_range_gap") or row["state"] != "completed" or view["outcome"] != "supported_in_scope":
        return
    try:
        brief = _prepare(conn, row, cache).brief
    except (Blocked, MissionError, findings.Unavailable):
        view.update(outcome="unverified", reason=_CHANGED)
        return
    view["candidate"] = brief
    if brief["task_id"]:
        view["reason"] = "An operator submitted the idea to the Strategy Developer. Validation is separate."
    elif brief["hold"]:
        view["reason"] = brief["hold"]
    else:
        view["reason"] = "Review this idea before commissioning a developer task."


def _metadata(conn: sqlite3.Connection, current: _Offer, task_id: int, idea_digest: str) -> dict:
    """Capture the study exposure and original task identity for the immutable queue receipt."""
    task = conn.execute("SELECT created_at FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
    # The control and filtered rule count as two prior looks. The
    # doubled-cost diagnostic repeats those legs, adding no variants.
    return {
        "digest": current.brief["digest"], "task_id": task_id, "task_created": task[0],
        "developer": _developer(conn), "idea_digest": idea_digest, "experiment_id": current.experiment["id"],
        "cutoff": current.brief["cutoff"], "parameters": repo.digest(json.loads(current.experiment["plan_json"])["params"]),
        "trials": 2,
    }


def submit(key: str, request: Submit) -> dict:
    """One action per study. A changed packet, worker, owner or data source invalidates consent."""
    try:
        with coordination._errors(), db.get_db() as conn, db.kv_read_scope(connection=conn), portfolio._budget(30):
            conn.execute("BEGIN")
            research_policy.status(conn)
            row = conn.execute(mandates.CURRENT + " AND d.id=?", (key,)).fetchone()
            if not row:
                raise MissionError("No research decision on this profile.", 404)
            if task := _receipt(conn, row, request.digest):
                return {"task_id": task, "disposition": "reused"}
            version = conn.execute("PRAGMA data_version").fetchone()[0]
            offer = _prepare(conn, row, {})
            if offer.brief["digest"] != request.digest:
                raise MissionError(_CHANGED)
            if not offer.brief["can_submit"]:
                raise MissionError(offer.brief["hold"] or _CHANGED)
            # The parent paper windows and candles can be expensive. Fence
            # their read snapshot on this connection instead of locking Stop.
            portfolio._begin_write(conn)
            if task := _receipt(conn, row, request.digest):
                return {"task_id": task, "disposition": "reused"}
            if version != conn.execute("PRAGMA data_version").fetchone()[0]:
                raise MissionError(_CHANGED)
            current = _prepare(conn, row, {}, source=offer.source, parent=offer.brief["parent_mission_id"])
            if current.brief["digest"] != request.digest or not current.brief["can_submit"]:
                raise MissionError(_CHANGED)
            idea_digest = strategy_creation._idea_digest(current.idea, "")
            receipt = strategy_creation._enqueue_idea(conn, "research:" + key, idea_digest, current.idea, None)
            if not receipt["ok"] or receipt["disposition"] != "created":
                raise MissionError("The developer task was blocked or has a conflicting submission receipt.")
            record = _metadata(conn, current, receipt["task_id"], idea_digest)
            conn.execute("""
                INSERT INTO research_commands(actor,operation,target,command_id,mission_id,request_digest,
                                               expected_version,response_json,created_at)
                VALUES(?,'commission',?,?,?,?,?,?,?)
            """, (OPERATOR, key, key, row["mission_id"], request.digest, row["version"], repo.encode(record), policy.now()))
            current.source.require(conn, current.experiment)
            mandates.check(conn, row)
            return {"task_id": receipt["task_id"], "disposition": "created"}
    except (Blocked, findings.Unavailable) as exc:
        raise MissionError(_CHANGED) from exc
    except RuntimeError as exc:
        raise MissionError("The developer queue is unavailable. Check the original decision.") from exc
