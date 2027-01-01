"""Execute a single authorized, frozen comparison without holding SQLite during simulation."""

from __future__ import annotations

import json
import sqlite3

from forven.db import get_db, get_db_immediate, kv_read_scope
from forven.research_missions import (
    authority, budgets, declarations, experiments, lifecycle, lineage, policy, references, repository as repo,
    review_sources,
)
from forven.research_missions.models import Blocked, SettingsStudy
from forven.work_budget import check_work_budget


def _load(lease: authority.Lease) -> tuple[dict, str]:
    with get_db_immediate() as conn:
        mission, experiment = authority.check(conn, lease, policy.now(), declared=False)
        if experiment["plan_json"]:
            return json.loads(experiment["plan_json"]), experiment["plan_digest"]
    check_work_budget()
    if mission["subject"] == "setting":
        plan = declarations.engine(mission).build_plan(
            as_of=experiment["authored_at"], study=SettingsStudy.model_validate_json(mission["study_json"]),
        )
    else:
        plan = experiments.prepare(
            market=mission["market"], timeframe=mission["timeframe"], source=mission["source"],
            as_of=experiment["authored_at"],
        )
    with get_db_immediate() as conn:
        now = policy.now()
        mission, experiment = authority.check(conn, lease, now, declared=False)
        if mission["schema_version"] == 2:
            if mission["strategy_id"]:
                plan["registration_digest"] = references.registration_digest(conn, mission["strategy_id"])
                plan["registered_sources"] = references.for_candidate(conn, mission["strategy_id"], as_of=plan["as_of"])
            plan["declaration"] = declarations.declare(plan)
        if (not declarations.matches(mission, plan) or experiment["plan_json"]
                or plan["as_of"] != experiment["authored_at"]):
            raise Blocked("scope_changed", "The prepared comparison no longer matches the approved scope.")
        plan["prior_evidence_ids"] = lineage.prior_ids(conn, mission, experiment, data_digest=plan["data_digest"])
        digest = experiments.plan_digest(plan)
        if mission["strategy_id"]:
            from forven.research_missions import candidate

            candidate.validate(conn, mission["strategy_id"], mission["candidate_digest"], plan)
        conn.execute(
            """UPDATE research_experiments SET state='declared',plan_json=?,plan_digest=?,cutoff=?,frozen_at=?
               WHERE id=? AND frozen_at IS NULL""",
            (repo.encode(plan), digest, plan["cutoff"], now, experiment["id"]),
        )
        for kind, reference in (
            ("declaration", digest), ("data_manifest", plan["data_digest"]), ("code", plan["code_digest"]),
            ("parameters", repo.digest([plan["params"], plan["control_params"]])),
        ):
            repo.evidence(conn, experiment, lease.attempt_id, kind, reference, now)
        repo.event(conn, lease.mission_id, "declared", now, payload={
            "experiment_id": experiment["id"], "plan": digest, "cutoff": plan["cutoff"],
        })
    return plan, digest


def _previews(conn: sqlite3.Connection, experiment_id: str) -> list[dict]:
    return [json.loads(row[0]) for row in conn.execute(
        """SELECT measurement_json FROM research_evidence
           WHERE experiment_id=? AND kind='preview' ORDER BY rowid""", (experiment_id,),
    )]


def _verified(
    conn: sqlite3.Connection, lease: authority.Lease, timestamp: str, digest: str, *, completing_pair: bool = False,
) -> tuple[sqlite3.Row, sqlite3.Row]:
    mission, experiment = authority.check(conn, lease, timestamp, completing_pair=completing_pair)
    if digest != experiment["plan_digest"]:
        raise Blocked("inputs_changed", "The experiment no longer matches its declaration.")
    budgets.require_verified(conn, experiment)
    return mission, experiment


def _start_preview(lease: authority.Lease, digest: str) -> None:
    """A slot becomes a real trial only at its first authorized engine invocation."""
    with get_db_immediate() as conn:
        now = policy.now()
        mission, experiment = _verified(conn, lease, now, digest)
        index = lifecycle.check_trials(conn, experiment["id"])
        if index >= 4:
            raise Blocked("undeclared", "All permitted comparisons have already been measured.")
        check_work_budget()
        if not experiment["consumed_at"]:
            conn.execute(
                "UPDATE research_experiments SET consumed_at=?,state='running' WHERE id=? AND consumed_at IS NULL",
                (now, experiment["id"]),
            )
            repo.event(conn, mission["id"], "experiment_started", now, payload={"experiment_id": experiment["id"]})
        repo.evidence(conn, experiment, lease.attempt_id, "preview_started", f"{digest}/{index}", now)


def _record(lease: authority.Lease, digest: str, receipt: dict) -> None:
    """A cooperative stop may retain its in-flight measurement, never authorize another."""
    with get_db_immediate() as conn:
        now = policy.now()
        authority.owner(conn, lease, now)
        experiment = repo.latest(conn, lease.mission_id)
        saved = _previews(conn, lease.experiment_id)
        index = len(saved)
        if (not experiment or experiment["id"] != lease.experiment_id or not experiment["consumed_at"]
                or digest != experiment["plan_digest"] or receipt.get("plan_digest") != digest
                or not conn.execute(
                    """SELECT 1 FROM research_evidence WHERE experiment_id=? AND attempt_id=?
                       AND kind='preview_started' AND reference=?""",
                    (lease.experiment_id, lease.attempt_id, f"{digest}/{index}"),
                ).fetchone()):
            raise Blocked("preview_unknown", "This observation does not match an authorized preview.")
        declarations.engine(repo.get(conn, lease.mission_id)).verify_previews([*saved, receipt], digest)
        repo.evidence(conn, experiment, lease.attempt_id, "preview", receipt["preview_id"], now, measurement=receipt)
        repo.event(conn, lease.mission_id, "preview_recorded", now, payload={
            "preview_id": receipt["preview_id"], "scenario": receipt["scenario"], "leg": receipt["leg"],
        })


def _publish(
    lease: authority.Lease, digest: str, report: dict, source: review_sources.CheckedSource | None = None,
) -> None:
    """Independently match the answer to all four durable preview receipts."""
    from forven.research_missions import overlap_study

    with overlap_study.verified_writer(lease.mission_id) as conn:
        now = policy.now()
        mission, experiment = _verified(conn, lease, now, digest)
        saved = _previews(conn, lease.experiment_id)
        if not experiment["consumed_at"] or lifecycle.check_trials(conn, lease.experiment_id) != 4:
            raise Blocked("preview_unknown", "The paired comparison is incomplete or cannot be verified.")
        result = declarations.engine(mission).report_from_receipts(json.loads(experiment["plan_json"]), saved, digest)
        if experiments.plan_digest(report) != experiments.plan_digest(result):
            raise Blocked("invalid_result", "The proposed report does not match the recorded comparison.")
        check_work_budget()
        conn.execute("UPDATE research_experiments SET state='review' WHERE id=?", (experiment["id"],))
        repo.event(conn, mission["id"], "evidence_verified", now, payload={
            "experiment_id": experiment["id"], "trials": result["preview_trials"],
            "simulations": result["simulation_count"],
        })
        lifecycle.finish_attempt(
            conn, repo.current_attempt(conn, mission["id"]), "completed", now,
            output={"mission_id": mission["id"], "experiment_id": experiment["id"], "verified": True},
        )
        conn.execute(
            """UPDATE research_experiments SET state='closed',conclusion=?,reason=?,report_json=? WHERE id=?""",
            (result["conclusion"], result["reason"], repo.encode(result), experiment["id"]),
        )
        if mission["schema_version"] == 2:
            from forven.research_missions import assessments

            assessments.record(conn, mission, experiment["id"], now)
        decision = mission["strategy_id"] and result["conclusion"] == "supported_in_scope"
        repo.change(conn, mission, "awaiting_decision" if decision else "completed", "complete", now,
                    reason="Review the registered candidate." if decision else "The declared comparison finished.",
                    summary=result["summary"], payload={"conclusion": result["conclusion"], "plan": digest})
        # A file replacement during the run must leave only the measured
        # previews, never a published report or an offer of validation.
        if mission["source"] == "local":
            if source is None or source.stamp is None:
                raise Blocked("inputs_changed", "The local comparison inputs could not be verified.")
            source.require(conn, experiment)


def run(lease: authority.Lease) -> None:
    # The legacy settings resolver also consults credential stores. Keep its
    # unscoped reads on a credential-free WAL snapshot throughout the synthetic
    # exercise. Every lease check separately validates current policy and inputs.
    with get_db() as conn:
        conn.execute("BEGIN")
        mission = repo.get(conn, lease.mission_id)
        if mission["initiator"] != "operator" and mission["subject"] == "strategy":
            from forven.research_missions.shadow_readiness import _credential_store_present
            if _credential_store_present(conn):
                raise Blocked("credential_store", "This exercise requires a disposable credential-free profile.")
            with kv_read_scope(connection=conn):
                return _run(lease)
    _run(lease)


def _run(lease: authority.Lease) -> None:
    plan, digest = _load(lease)
    # Recheck local prices, funding and the protected boundary before even the
    # offline request if a worker is continuing an old declaration.
    with get_db() as conn:
        engine = declarations.engine(repo.get(conn, lease.mission_id))
        source = review_sources.capture_local(conn, plan, digest) if plan.get("source") == "local" else None
    engine.revalidate(plan, expected_digest=digest)
    budgets.confirm(lease)
    with get_db_immediate() as conn:
        _verified(conn, lease, policy.now(), digest)
        lifecycle.check_trials(conn, lease.experiment_id)
        saved = _previews(conn, lease.experiment_id)

    def check_active() -> None:
        check_work_budget()
        with get_db_immediate() as conn:
            _verified(conn, lease, policy.now(), digest, completing_pair=True)

    options = {"check_active": check_active} if plan.get("subject") == "setting" else {}
    report = engine.execute(
        plan, expected_digest=digest, completed=saved,
        boundary=lambda: _start_preview(lease, digest),
        record_preview=lambda receipt: _record(lease, digest, receipt),
        **options,
    )
    _publish(lease, digest, report, source)
