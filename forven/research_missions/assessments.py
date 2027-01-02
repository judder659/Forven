"""Freeze verified diagnostics and a deliberately small, author-blind evidence packet."""

from __future__ import annotations

import json
import sqlite3

from forven.db import kv_read_scope
from forven.research_missions import budgets, declarations, diagnostics, ledger, lineage, references, repository as repo
from forven.research_missions.models import Blocked, MissionError, OPERATOR

MAX_PACKET_BYTES = 16_384


def experiment(conn: sqlite3.Connection, experiment_id: str) -> sqlite3.Row:
    row = conn.execute(
        """SELECT e.* FROM research_experiments e JOIN research_missions m ON m.id=e.mission_id
           WHERE e.id=? AND m.owner=? AND m.origin='operator'""", (experiment_id, OPERATOR),
    ).fetchone()
    if not row:
        raise MissionError("Experiment not found in this profile.", 404)
    return row


def _measures(subject: str, receipt: dict) -> dict:
    # Explicit allowlists. Never send a raw receipt, operator narrative, strategy
    # source, unbounded error message or the author's interpretation to review.
    if subject == "setting":
        names = ("valid", "valid_rejections", "attempts", "failures", "duplicates", "valid_per_hour",
                 "cost_per_valid_microusd", "scan_p95_ms", "elapsed_min", "effective_limit",
                 "peak_in_flight", "peak_running", "peak_queued", "claims", "max_queue_wait_min")
        return {leg: {key: receipt[leg][key] for key in names} for leg in ("baseline", "variant")}
    measures = {part: {key: receipt[part][key] for key in ("trades", "marked_open", "net_pct")}
                for part in ("early", "later")}
    names = ("prefixes", "first_affected_bar")
    if receipt["scenario"] == "normal":
        names += ("exit_week_pp",)
    measures["facts"] = {key: receipt["facts"][key] for key in names}
    return measures


def _packet(plan: dict, rows: list[dict], attempts: int, evidence: list[sqlite3.Row], report: dict) -> dict:
    declaration = plan["declaration"]
    subject = declaration["subject"]
    facts = (
        ("setting", "baseline", "variant", "limits", "minimum_valid", "quality", "repeats", "simulation")
        if subject == "setting" else
        ("market", "timeframe", "start", "later_start", "end", "causal_timing", "rule", "fee_bps",
         "slippage_bps", "include_funding", "minimum_trades")
    )
    conditions = {key: plan[key] for key in facts}
    if subject == "setting":
        conditions["resources"] = {key: plan["resources"][key] for key in (
            "host_slots", "daily_budget", "spend_cap_microusd", "tick_minutes", "scan_minutes", "outside_idea_share_pct",
        )}
        conditions["worker_policy"] = {key: plan["worker_policy"][key] for key in (
            "mode", "identities", "max_running_per_identity", "execution_slots", "dispatch", "order",
        )}
    packet = {
        "subject": subject, "source": plan["source"], "claim": plan["claim"], "control": plan["control"],
        "primary": {key: declaration[key] for key in (
            "primary_outcome", "units", "minimum_gain", "sample", "variants", "trial_limit", "disproof", "stop",
        )},
        "conditions": conditions, "code_digest": plan["code_digest"],
        "data_digest": plan["data_digest"], "attempts": attempts, "prior_observations": len(plan["prior_evidence_ids"]),
        "evidence": [
            {"id": item["id"], "scenario": receipt["scenario"], "leg": receipt["leg"],
             **_measures(subject, receipt)}
            for item, receipt in zip(evidence, report["previews"], strict=True)
        ],
        "check_version": diagnostics.VERSION, "diagnostics": rows,
    }
    if len(repo.encode(packet).encode()) > MAX_PACKET_BYTES:
        raise Blocked("packet_limit", "The evidence exceeds the bounded review context.")
    return packet


def _derive(conn: sqlite3.Connection, mission: sqlite3.Row, exp: sqlite3.Row) -> dict:
    """Verify immutable facts independently of the experiment's prose and review state."""
    plan = json.loads(exp["plan_json"])
    digest = exp["plan_digest"]
    engine = declarations.engine(mission)
    if (exp["state"] != "closed" or not exp["report_json"] or mission["schema_version"] != 2
            or repo.digest(plan) != digest or not declarations.matches(mission, plan)
            or exp["claim"] != engine.CLAIM or exp["control"] != engine.CONTROL
            or plan["prior_evidence_ids"] != lineage.prior_ids(conn, mission, exp)
            or plan["rule_digest"] != engine.rule_digest() or exp["authored_at"] != plan["as_of"]
            or exp["cutoff"] != plan["cutoff"] or exp["scope_digest"] != repo.digest(repo.scope(mission))
            or repo.latest(conn, mission["id"])["id"] != exp["id"]):
        raise Blocked("stale", "The original experiment, code or evidence changed. A new revision is required.")
    with kv_read_scope(connection=conn):
        engine.verify_policy(plan)
    references.verify(conn, mission, plan)
    ledger.check_receipts(conn, mission["id"])
    budgets.require_verified(conn, exp)
    evidence = conn.execute(
        """SELECT p.* FROM research_evidence p JOIN research_attempts a ON a.id=p.attempt_id
           WHERE p.experiment_id=? AND p.mission_id=? AND p.kind='preview' AND p.visibility='operator'
             AND p.scope_digest=? AND p.missing_reason IS NULL AND a.experiment_id=p.experiment_id
             AND a.mission_id=p.mission_id ORDER BY p.rowid""", (exp["id"], mission["id"], exp["scope_digest"]),
    ).fetchall()
    started = conn.execute(
        "SELECT reference FROM research_evidence WHERE experiment_id=? AND kind='preview_started' ORDER BY rowid",
        (exp["id"],),
    ).fetchall()
    if len(evidence) != 4 or [r[0] for r in started] != [f"{digest}/{n}" for n in range(4)]:
        raise Blocked("missing_evidence", "The four verified, predeclared measurements are required.")
    receipts = [json.loads(row["measurement_json"]) for row in evidence]
    report = engine.report_from_receipts(plan, receipts, digest)
    if (repo.encode(report) != exp["report_json"] or report["conclusion"] != exp["conclusion"]
            or any(receipt["preview_id"] != row["reference"] for receipt, row in zip(receipts, evidence, strict=True))):
        raise Blocked("missing_evidence", "The stored report cannot be reproduced from the supplied evidence.")
    attempts = conn.execute(
        "SELECT COUNT(*) FROM research_attempts WHERE experiment_id=?", (exp["id"],),
    ).fetchone()[0]
    rows = diagnostics.evaluate(plan, report, [item["id"] for item in evidence])
    packet = _packet(plan, rows, attempts, evidence, report)
    return {
        "plan_digest": digest, "check_version": diagnostics.VERSION,
        "input_digest": repo.digest([exp["revision"], digest, attempts, [r["receipt_digest"] for r in receipts]]),
        "diagnostics_json": repo.encode(rows), "packet_json": repo.encode(packet), "packet_digest": repo.digest(packet),
    }


def record(conn: sqlite3.Connection, mission: sqlite3.Row, experiment_id: str, timestamp: str) -> None:
    """Persist before the transaction closing the comparison is visible to a reviewer."""
    fields = _derive(conn, mission, experiment(conn, experiment_id))
    conn.execute(
        """INSERT INTO research_assessments(experiment_id,plan_digest,input_digest,check_version,
              diagnostics_json,packet_json,packet_digest,created_at)
           VALUES(:id,:plan_digest,:input_digest,:check_version,:diagnostics_json,:packet_json,:packet_digest,:now)""",
        {**fields, "id": experiment_id, "now": timestamp},
    )


def current(conn: sqlite3.Connection, exp: sqlite3.Row, snapshot: sqlite3.Row) -> None:
    """Rebuild on use. A stale first review remains history and can never certify new evidence."""
    try:
        fields = _derive(conn, repo.public_mission(conn, exp["mission_id"]), exp)
        if all(snapshot[k] == value for k, value in fields.items()):
            return
    except (ValueError, KeyError, IndexError, TypeError, OverflowError, OSError):
        pass
    raise Blocked("stale", "The original evidence cannot be verified. A new revision is required.")
