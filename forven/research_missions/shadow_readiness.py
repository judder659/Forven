"""Observe one Directed data blocker using only the authorized local selection."""

from __future__ import annotations

import json
import sqlite3
import time

from forven.dataeng.revisions import read_only_pins
from forven.db import kv_read_scope
from forven.research_missions import (
    authority, dispatch, experiment_inputs, experiments, policy, references, repository as repo, review_sources,
)
from forven.research_missions.models import Blocked, OPERATOR
from forven.work_budget import WorkDeadlineExceeded, check_work_budget, work_budget

# A historical gap, a text mention or a setting/review that uses the same
# market cannot qualify. Require both the latest revision and its last pair.
_ELIGIBLE = repo.MISSIONS + """
    WHERE m.owner=? AND m.origin='operator' AND m.state='blocked'
      AND m.source='local' AND m.market=? AND m.timeframe=?
      AND COALESCE(s.subject,'strategy')='strategy'
      AND EXISTS (
          SELECT 1 FROM research_experiments e JOIN research_attempts a
            ON a.mission_id=e.mission_id AND a.experiment_id=e.id
          WHERE e.mission_id=m.id AND e.revision=(
              SELECT MAX(revision) FROM research_experiments WHERE mission_id=m.id)
            AND e.state='blocked' AND e.conclusion='untested'
            AND e.reason='data_gap' AND e.report_json IS NULL
            AND a.step='paired' AND a.role=? AND a.attempt_number=(
                SELECT MAX(attempt_number) FROM research_attempts
                WHERE mission_id=m.id AND experiment_id=e.id AND step='paired')
            AND a.status='blocked' AND a.failure_class='data_gap' AND a.ended_at IS NOT NULL)
"""
_SCOPE = (OPERATOR, experiment_inputs.MARKET, experiment_inputs.TIMEFRAME, dispatch.AGENT)
_UNVERIFIED = (Blocked, OSError, RuntimeError, ValueError, TypeError, KeyError, OverflowError, sqlite3.Error)
_Proof = tuple[dict, review_sources.CheckedSource]


class _Reading(dict):
    """Carry the pre-write check in memory only. Never serialize it with the public fields."""

    __slots__ = ("proof",)
    proof: _Proof | None


def _credential_store_present(conn: sqlite3.Connection) -> bool:
    # The ordinary settings reader also opens stored credentials. Only call it
    # when the same SQLite snapshot proves both records absent.
    from forven.settings_apply import _SETTINGS_API_KEYS_STORAGE_KEY, _SETTINGS_SECRET_STORAGE_KEY

    return conn.execute(
        "SELECT 1 FROM kv WHERE key IN (?,?) LIMIT 1", (_SETTINGS_SECRET_STORAGE_KEY, _SETTINGS_API_KEYS_STORAGE_KEY),
    ).fetchone() is not None


def unchanged(conn: sqlite3.Connection, item: dict) -> bool:
    """Recheck policy and file metadata after waiting for the writer, without reading Parquet."""
    if not isinstance(item, _Reading):
        return False
    if item.proof is None:
        return item["code"] == "data_unverified"
    inputs, before = item.proof
    try:
        if not conn.in_transaction or _credential_store_present(conn):
            return False
        return before == review_sources.capture_local(conn, inputs, before.plan_digest)
    except WorkDeadlineExceeded:
        raise
    except _UNVERIFIED:
        return False


def _in_time(mission: sqlite3.Row, now: str) -> bool:
    updated, at, deadline = (references.utc_time(t) for t in (mission["updated_at"], now, mission["deadline"]))
    return updated is not None and at is not None and deadline is not None and updated <= at < deadline


def current(conn: sqlite3.Connection, key: str, version: int) -> bool:
    """Fence publication under the writer without reopening any market files."""
    if not policy.shadow_enabled():
        return False
    row = conn.execute(_ELIGIBLE + " AND m.id=? AND m.version=?", (*_SCOPE, key, version)).fetchone()
    return row is not None and _in_time(row, policy.now())


def _observe(
    conn: sqlite3.Connection, mission: sqlite3.Row, exp: sqlite3.Row,
) -> tuple[str, dict, _Proof | None]:
    pin = references.utc_time(exp["authored_at"])
    updated = references.utc_time(mission["updated_at"])
    if pin is None or updated is None or pin > updated or _credential_store_present(conn):
        return "data_unverified", {}, None
    if exp["plan_json"] is not None and not exp["plan_json"]:
        return "data_unverified", {}, None
    authority.validate_scope(conn, mission, exp)
    request = dict(market=mission["market"], timeframe=mission["timeframe"], source="local", as_of=exp["authored_at"])
    if mission["strategy_id"] and not exp["plan_json"]:
        from forven.research_missions import candidate

        # A registration can have a narrower selection period than the profile.
        if mission["schema_version"] == 2:
            references.for_candidate(conn, mission["strategy_id"], as_of=exp["authored_at"])
        inputs = experiments._manifest(**request)
        candidate.validate(conn, mission["strategy_id"], mission["candidate_digest"], inputs)
    else:
        inputs = experiment_inputs.resolve_inputs(**request)
    # The stamps detect changes during the read. They include file metadata
    # outside this selection, so never use them for deduplication.
    digest = repo.digest(inputs)
    before = review_sources.capture_local(conn, inputs, digest)
    evidence = {k: inputs[k] for k in ("start", "end", "warmup", "funding_source")}
    try:
        if exp["plan_json"]:
            # Includes the original feed and frame digest when already frozen.
            experiments.revalidate(json.loads(exp["plan_json"]), expected_digest=exp["plan_digest"])
        else:
            frame = experiment_inputs.load_inputs(inputs)
            evidence.update(experiments._input_digests(inputs, frame))
        code = "data_ready"
    except Blocked as exc:
        from forven.data import AsOfReconstructionError

        if exc.code != "data_gap" or isinstance(exc.__cause__, AsOfReconstructionError):
            raise
        code = "data_missing"
    if before != review_sources.capture_local(conn, inputs, digest):
        return "data_unverified", {}, None
    return code, evidence, (inputs, before)


def sample(
    conn: sqlite3.Connection, now: str, *, after: int = 0, limit: int = 4,
) -> tuple[list[dict], int]:
    """Read a bounded page without holding a writer. Zero restarts the sweep."""
    if not policy.shadow_enabled() or limit <= 0:
        return [], 0
    if conn.in_transaction:
        raise ValueError("Readiness requires a connection outside a transaction.")
    conn.execute("BEGIN DEFERRED")
    try:
        return _page(conn, now, after, min(limit, 4))
    finally:
        conn.rollback()


def _page(conn: sqlite3.Connection, now: str, after: int, size: int) -> tuple[list[dict], int]:
    rows = conn.execute(
        _ELIGIBLE + " AND m.sequence>? ORDER BY m.sequence LIMIT ?", (*_SCOPE, after, size + 1),
    ).fetchall()
    results = []
    with kv_read_scope(connection=conn), read_only_pins(), work_budget(time.monotonic() + 5):
        for mission in rows[:size]:
            if not _in_time(mission, now):
                continue
            key, version = mission["id"], mission["version"]
            exp = repo.latest(conn, key)
            if exp is None or not current(conn, key, version):
                continue
            try:
                check_work_budget()
                code, evidence, proof = _observe(conn, mission, exp)
                check_work_budget()
            except WorkDeadlineExceeded:
                raise
            except _UNVERIFIED:
                code, evidence, proof = "data_unverified", {}, None
            fingerprint = repo.digest([
                key, version, exp["id"], exp["scope_digest"], exp["authored_at"], exp["plan_digest"], code, evidence,
            ])
            item = _Reading(key=key, version=version, code=code, fingerprint=fingerprint)
            item.proof = proof
            results.append(item)
    return results, rows[size - 1]["sequence"] if len(rows) > size else 0
