"""Run isolated simulations on the existing bounded job service.

Worker parameters expose a digest only. Provenance and normalized inputs stay
in the operator's portfolio ledger, entirely separate from the strategy ladder.
"""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Any, Literal

from pydantic import model_validator

from forven.dataeng import jobs
from forven.db import get_db_immediate
from forven.portfolio import ledger, trials
from forven.portfolio.examples import rehearsal
from forven.portfolio.history import Replay
from forven.portfolio.models import ENGINE, Frozen, PolicySnapshot, encode
from forven.portfolio.read_model import read
from forven.portfolio.replay import Experiment, simulate

KIND = "portfolio_replay"


class Request(Frozen):
    example: Literal["acceptance"] | None = None
    replay: Replay | None = None

    @model_validator(mode="after")
    def single_source(self) -> Request:
        if bool(self.example) == bool(self.replay):
            raise ValueError("select_one_input")
        return self


def _public_job(job: dict) -> dict:
    progress = job.get("progress") or {}
    done, total = progress.get("done") or 0, progress.get("total")
    return {
        "id": job["id"],
        "type": KIND,
        "status": job["status"],
        "created_at": job["created_at"],
        "updated_at": job["updated_at"],
        "error": "Replay failed" if job.get("error") else None,
        "result_id": (job.get("result") or {}).get("run_id"),
        "progress": f"{int(done)} / {int(total)}" if total else None,
    }


def job_status(job_id: str) -> dict | None:
    job = jobs.get_job(job_id)
    return _public_job(job) if job and job["kind"] == KIND else None


def recent_jobs(
    limit: int, *, status: str | list[str] | None = None, order_by_update: bool = False,
) -> list[dict]:
    try:
        if not order_by_update:
            return [_public_job(job) for job in jobs.list_jobs(kinds=[KIND], status=status, limit=limit)["jobs"]]
        latest = []
        while len(latest) < limit:
            page_size = min(limit - len(latest), 500)
            page = jobs.list_jobs(
                kinds=[KIND], status=status, limit=page_size, offset=len(latest), order_by_update=order_by_update,
            )["jobs"]
            latest.extend(_public_job(job) for job in page)
            if len(page) < page_size:
                break
        return latest
    except sqlite3.OperationalError:
        return []  # old data-manager installations still have their incumbent jobs


def cancel_job(job_id: str) -> dict | None:
    if job_status(job_id) is None:
        return None
    job = jobs.cancel_job(job_id)
    return {
        "status": job["status"],
        "message": job.get("message") or "Cancellation requested",
    }


def _publish(
    tape: Replay, result: Experiment, context: jobs.JobContext | None = None
) -> None:
    """Short writes of immutable, deduplicated chunks. Publish the run marker last.

    Partial work from a cancelled or crashed replay is never visible as a
    comparison. Re-running the identical inputs resumes via idempotent inserts.
    """
    run_id = result.run_id
    for path in (*result.paths, *result.stressed):
        path_id = path.report["run_id"]
        for i in range(0, len(path.batches), 8):
            if context:
                context.check_cancel()
            chunks = [
                (
                    PolicySnapshot.model_validate(record["inputs"]["policy"]),
                    ledger.prepare_batch(**record),
                )
                for record in path.batches[i : i + 8]
            ]
            with get_db_immediate(timeout_seconds=2) as conn:
                for policy, prepared in chunks:
                    ledger.policy(conn, path_id, policy)
                    ledger.write_batch(conn, prepared)
                    conn.execute(
                        """INSERT INTO portfolio_run_batches(path_id,batch_id,run_id) VALUES(?,?,?)
                           ON CONFLICT(path_id,batch_id) DO NOTHING""",
                        (path_id, prepared.batch_id, run_id),
                    )
        for i in range(0, len(path.events), 100):
            if context:
                context.check_cancel()
            with get_db_immediate(timeout_seconds=2) as conn:
                for event in path.events[i : i + 100]:
                    ledger.event(conn, scope=path_id, **event)
    manifest, payload = encode(tape), encode(result.summary)
    if context:
        context.check_cancel()
    with get_db_immediate(timeout_seconds=2) as conn:
        if context:
            row = conn.execute(
                "SELECT status,cancel_requested FROM data_jobs WHERE id=?",
                (context.job_id,),
            ).fetchone()
            if not row or row[0] != "running" or row[1]:
                raise jobs.JobCancelled("Cancelled before publication")
        existing = conn.execute(
            "SELECT manifest,result FROM portfolio_runs WHERE run_id=?", (run_id,)
        ).fetchone()
        if existing:
            if tuple(existing) != (manifest, payload):
                raise ledger.Conflict("replay_identity_conflict")
            return
        conn.execute(
            """INSERT INTO portfolio_runs(run_id,scope,created_ms,manifest,result) VALUES (?,?,?,?,?)""",
            (
                run_id,
                tape.frames[0].batch.snapshot.scope.key,
                time.time_ns() // 1_000_000,
                manifest,
                payload,
            ),
        )


def _now() -> int:
    return time.time_ns() // 1_000_000


def register(plan: trials.Plan) -> dict:
    prepared = trials.prepare(plan)
    with get_db_immediate(timeout_seconds=0.25) as conn:
        return trials.register(conn, prepared, _now())


def trial_list() -> dict:
    with read() as conn:
        return {"items": trials.recent(conn, 50), "activation_allowed": False}


def trial_example() -> dict:
    from forven.portfolio.history import DAY

    now = _now()
    start = (now // DAY + 2) * DAY
    end = start + 35 * DAY
    plan = trials.protocol(rehearsal()).model_dump(mode="json")
    plan["mode"] = "shadow"
    plan["standards"].update(
        declared_ms=now,
        development_end_ms=now - DAY,
        evaluation_ms=start,
        end_ms=end,
        rationale="example-review-every-assumption",
    )
    plan["policy"].update(effective_ms=now - 1, expires_ms=end)
    for contract in plan["profiles"]:
        contract["known_ms"] = now - 1
    plan["expected_scans"] = list(range(start, end, DAY // 6))
    return trials.Plan.model_validate(plan).model_dump(mode="json", exclude={"pool"})


def trial_manifest(trial_id: str) -> dict:
    with read() as conn:
        row = conn.execute(
            "SELECT manifest FROM portfolio_trials WHERE trial_id=?", (trial_id,)
        ).fetchone()
    if not row:
        raise LookupError("trial_unknown")
    return json.loads(row[0])


def _record_input(tape: Replay, digest: str) -> dict | None:
    if tape.provenance != "prospective":
        return None
    try:
        plan = trials.prepare(trials.protocol(tape))
    except ValueError:
        plan = None
    with get_db_immediate(timeout_seconds=0.25) as conn:
        return trials.assignment(conn, tape, plan, digest, _now())


def enqueue(body: Request) -> dict:
    tape = body.replay or rehearsal()
    if len(encode(tape)) > 12_000_000:
        raise ValueError("replay_too_large")
    digest = tape.run_id
    registration = _record_input(tape, digest)

    def run(context: jobs.JobContext) -> dict[str, str]:
        def progress(done: int, total: int) -> None:
            if done % 4 == 0 or done == total:
                context.check_cancel()
                context.progress(done, total, unit="frame evaluations")

        simulation = simulate(tape, progress, registration=registration)
        context.note("Writing decision evidence")
        _publish(tape, simulation, context)
        return {"run_id": simulation.run_id}

    job = jobs.submit(
        KIND,
        run,
        title="Portfolio comparison",
        origin="portfolio",
        lane="portfolio",
        params={"digest": digest, "engine": ENGINE},
        dedupe_key=f"{KIND}:{digest}",
    )
    return {**_public_job(job), "run_id": digest, "simulation_only": True}


def comparison(run_id: str) -> dict[str, Any]:
    with read() as conn:
        row = conn.execute(
            "SELECT result,created_ms FROM portfolio_runs WHERE run_id=?",
            (run_id,),
        ).fetchone()
        if not row:
            raise LookupError("run_unknown")
        return {**json.loads(row[0]), "created_ms": row[1]}


def runs(limit: int) -> dict:
    with read() as conn:
        rows = conn.execute(
            """SELECT run_id,created_ms,json_extract(result,'$.mode') AS mode,
                      json_extract(result,'$.provenance') AS provenance, json_extract(result,'$.frames') AS frames
               FROM portfolio_runs ORDER BY created_ms DESC,run_id LIMIT ?""",
            (limit,),
        ).fetchall()
    return {
        "schema_version": 1,
        "items": [dict(row) for row in rows],
        "jobs": recent_jobs(10),
    }


def example() -> dict:
    return rehearsal().model_dump(mode="json")
