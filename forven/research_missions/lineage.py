"""Keep prior observations visible when a question is revised or a candidate is revisited."""

from __future__ import annotations

import json
import sqlite3

from forven.research_missions import experiments, ledger
from forven.research_missions.models import Blocked


def admit_candidate(conn: sqlite3.Connection, mission: sqlite3.Row) -> None:
    """Two authorities cannot independently widen the observed history of the same registration."""
    if not mission["strategy_id"]:
        return
    other = conn.execute(
        """SELECT m.id FROM research_missions m WHERE m.strategy_id=? AND m.candidate_task_key=? AND m.id<>? AND (
            m.state IN ('active','awaiting_decision') OR EXISTS (
                SELECT 1 FROM research_attempts a WHERE a.mission_id=m.id AND a.status='stopping'
            ) OR (m.state IN ('paused','blocked') AND EXISTS (
                SELECT 1 FROM research_experiments e WHERE e.mission_id=m.id AND e.consumed_at IS NOT NULL
            ))) LIMIT 1""", (mission["strategy_id"], mission["candidate_task_key"], mission["id"]),
    ).fetchone()
    if other:
        raise Blocked("candidate_busy", "Finish the previous comparison for this candidate before starting another.")


def prior_ids(
    conn: sqlite3.Connection, mission: sqlite3.Row, experiment: sqlite3.Row, *, data_digest: str | None = None,
) -> list[str]:
    """Only private, verified measurements belong in the declaration, never a raw task or transcript."""
    if mission["schema_version"] == 2:
        if data_digest is None and experiment["plan_json"]:
            data_digest = json.loads(experiment["plan_json"])["data_digest"]
        # The same canned workload or fixed market rule is still a replay when
        # requested in a different mission. The declaration itself is the
        # append-only boundary. Late observations cannot rewrite what was seen.
        return [r[0] for r in conn.execute(
            """SELECT p.id FROM research_evidence p JOIN research_missions m ON p.mission_id=m.id
               JOIN research_experiments e ON e.id=p.experiment_id
               WHERE m.owner=? AND p.kind='preview' AND p.visibility='operator' AND e.id<>?
                 AND ((m.id=? AND e.revision<?)
                      OR (COALESCE(json_extract(e.scope_json,'$.subject'),'strategy')=?
                          AND json_extract(e.scope_json,'$.source')=?
                          AND (json_extract(e.scope_json,'$.rule_digest')=?
                               OR json_extract(e.plan_json,'$.data_digest')=?))
                      OR (json_extract(e.scope_json,'$.strategy_id')=? AND json_extract(e.scope_json,'$.candidate_digest')=?))
                 AND p.rowid<COALESCE((SELECT rowid FROM research_evidence
                                     WHERE experiment_id=? AND kind='declaration'),9223372036854775807)
               ORDER BY p.rowid""", (mission["owner"], experiment["id"], mission["id"], experiment["revision"],
                                     mission["subject"], mission["source"], mission["rule_digest"], data_digest,
                                     mission["strategy_id"], mission["candidate_digest"], experiment["id"]),
        )]
    return [r[0] for r in conn.execute(
        """SELECT p.id FROM research_evidence p JOIN research_missions m ON p.mission_id=m.id
           JOIN research_experiments e ON e.id=p.experiment_id
           WHERE m.owner=? AND p.kind='preview' AND p.visibility='operator'
             AND ((m.id=? AND e.revision<?) OR (m.id<>? AND m.strategy_id=? AND m.candidate_digest=?))
           ORDER BY p.rowid""",
        (mission["owner"], mission["id"], experiment["revision"], mission["id"],
         mission["strategy_id"], mission["candidate_digest"]),
    )]


def trial_count(conn: sqlite3.Connection, mission: sqlite3.Row, experiment: sqlite3.Row) -> int:
    """A cost stress is a diagnostic for the same leg. A new revision is a new observed trial."""
    scope = json.loads(experiment["plan_json"])
    if scope["prior_evidence_ids"] != prior_ids(conn, mission, experiment):
        raise Blocked("inputs_changed", "The previous observations for this candidate changed.")
    observed: set[tuple[str, str]] = set()
    for row in conn.execute(
        """SELECT e.id,e.plan_digest,e.mission_id,m.candidate_digest FROM research_experiments e
           JOIN research_missions m ON e.mission_id=m.id
           WHERE m.strategy_id=? AND m.candidate_task_key=? AND e.consumed_at IS NOT NULL ORDER BY e.rowid""",
        (mission["strategy_id"], mission["candidate_task_key"]),
    ):
        if row["candidate_digest"] != mission["candidate_digest"]:
            raise Blocked("candidate_changed", "The original registration for an earlier trial cannot be verified.")
        ledger.check_receipts(conn, row["mission_id"])
        started = conn.execute(
            "SELECT COUNT(*) FROM research_evidence WHERE experiment_id=? AND kind='preview_started'", (row["id"],),
        ).fetchone()[0]
        saved = [json.loads(item[0]) for item in conn.execute(
            "SELECT measurement_json FROM research_evidence WHERE experiment_id=? AND kind='preview' ORDER BY rowid",
            (row["id"],),
        )]
        if not started or started != len(saved):
            raise Blocked("preview_unknown", "An earlier trial for this candidate still needs a verified result.")
        experiments.verify_previews(saved, row["plan_digest"])
        observed.update((row["id"], receipt["leg"]) for receipt in saved)
    if len(observed) < 2:
        raise Blocked("preview_unknown", "The original preview count could not be established.")
    return len(observed)
