"""Bounded repair queue for an engine-only change to an admitted paper book.

A normal Gauntlet may optimize or move a strategy. The paper book is frozen:
only a private replay of its accepted configuration can renew paper entries.
The original promotion and all live, probation and holdout evidence stay intact.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, get_args

import psutil

from forven.backtest_publication import strategy_snapshot
from forven.engine_provenance import BACKTEST_ENGINE_VERSION
from forven.gauntlet.worker import owner_is_alive, process_owner, spare_slot
from forven.research_holdout import HoldoutConfigurationError, UNREADABLE_POLICY, protected_cutoff
from forven.strategies.execution_contract import contract_error
from forven.system_mode_state import MODE_MANUAL, read_system_mode
from forven.transition_evidence import (
    VALIDATION_PENDING_STATUSES, VISIBLE_BASELINE_SQL, VISIBLE_EVIDENCE_SQL,
    evidence_timestamp, execution_profile_trials, is_nonresult_validation_row, result_object, validation_artifacts,
    validation_job_status, validation_placeholder_current,
)

if TYPE_CHECKING:
    from forven.gauntlet.peer_replay import PeerReplay

log = logging.getLogger(__name__)
PaperRevalidationStatus = Literal["queued", "running", "retry", "held", "passed"]
_STATES = get_args(PaperRevalidationStatus)
_PAPER = ("paper", "paper_trading")
_ACTOR = "paper_engine_revalidation"
_CODES = {
    "queued": ("The engine changed after paper admission.", "Wait for the local evidence check."),
    "running": ("Checking the original paper configuration on this engine.", "Keep Forven running."),
    "open_position": ("A position is still open.", "The check will start after it closes. Exits stay available."),
    "validation_pending": ("Another validation is still running.", "Wait for the current run to finish."),
    "prior_live": ("This paper book followed a live demotion.", "Review the prior live baseline and validate a new paper configuration."),
    "operator_review": ("This strategy needs an operator decision.", "Review Approvals and the strategy's evidence."),
    "strategy_changed": ("The strategy or execution settings changed.", "Review the differences and run Gauntlet again."),
    "optimizer_market": ("The parameter search cannot be matched to the approved market.",
                         "Check the original search and confirmation markets before another validation."),
    "implementation": ("The approved strategy could not run as written.",
                       "Review the code and its source identity. Validate any correction through Gauntlet."),
    "missing_history": ("The original confirmation or its history is unavailable.", "Restore the confirmation or rerun Gauntlet."),
    "missing_data": ("The local market history cannot support this check.", "Check data coverage before rerunning Gauntlet."),
    "policy_changed": ("The admission policy changed during validation.", "The next check will use the latest thresholds."),
    "holdout_review": ("The held-back test requires review.", "Review the original test in the strategy's evidence."),
    "holdout_configuration": ("The research cutoff could not be verified.",
                              "Restore the saved research holdout in Research settings and review the cutoff."),
    "engine_changed": ("The previous result has no compatible execution contract.", "Run Gauntlet on the current settings."),
    "confirmation": ("The new confirmation did not meet the paper requirements.", "Review the strategy and rerun Gauntlet."),
    "return_reject": ("The confirmation return fell short.", "Review the scored return after costs."),
    "drawdown_reject": ("The confirmation exceeded the drawdown limit.", "Review peak-to-trough losses."),
    "profit_factor_reject": ("The confirmation profit factor fell short.", "Compare gross gains with gross losses."),
    "sharpe_reject": ("The confirmation Sharpe ratio fell short.", "Review returns relative to their variability."),
    "win_rate_reject": ("The confirmation win rate fell short.", "Review the wins and losses on the scored trades."),
    "regime_coverage": ("Too few market conditions had enough trades to compare.",
                        "Review the regime split. The same sample cannot establish performance across conditions."),
    "fold_coverage": ("Too few walk-forward periods had usable evidence.",
                      "Review trading frequency and the time covered by each period."),
    "wfa_both_reject": ("The original walk-forward test failed and too few usable periods were positive.",
                        "Review the measured periods and validate any revised strategy through Gauntlet."),
    "sample_insufficient": ("Too few trades were available for the check.",
                            "Review the sample length before starting a new validation."),
    "unverified_test": ("A required check has no verifiable result.", "Inspect the validation evidence in Gauntlet."),
    "cost_stress": ("Sharpe was zero or lower with doubled fees and slippage.",
                    "Review turnover and trade costs before reconsidering the strategy."),
    "robustness": ("Current robustness evidence does not clear the paper gate.", "Review the tests in Gauntlet."),
    "intervals": ("The required intervals do not have current evidence.", "Check the timeframes and their data coverage."),
    "source": ("The market data source needs verification.", "Review the data source and coverage."),
    "insufficient_confidence": ("Current selection-bias evidence does not clear the paper gate.", "Review Deflated Sharpe."),
    "runtime": ("The isolated check could not finish.", "Check Diagnostics and available resources."),
    "passed": ("Current paper checks passed for the unchanged strategy.",
               "Paper entries can resume. A full Gauntlet validation is required before probation."),
}
_SCHEMA = """
CREATE TABLE IF NOT EXISTS paper_engine_revalidation (
    strategy_id TEXT NOT NULL REFERENCES strategies(id) ON DELETE CASCADE ON UPDATE CASCADE,
    engine_version INTEGER NOT NULL,
    admission_id INTEGER NOT NULL,
    stage_changed_at TEXT,
    status TEXT NOT NULL,
    reason_code TEXT NOT NULL,
    replay_revision INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT,
    queued_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    result_id TEXT,
    lease TEXT,
    owner_json TEXT,
    reviewed_holdout TEXT,
    PRIMARY KEY (strategy_id, engine_version)
)
"""
_ACTIVE = """
FROM paper_engine_revalidation q JOIN strategies s ON s.id=q.strategy_id
WHERE q.engine_version=:engine AND s.stage IN ('paper','paper_trading')
  AND s.stage_changed_at IS q.stage_changed_at
"""
_ORDER = """ ORDER BY CASE q.status WHEN 'running' THEN 0 WHEN 'queued' THEN 1
                          WHEN 'retry' THEN 2 WHEN 'held' THEN 3 ELSE 4 END,
                      q.queued_at, q.admission_id, q.strategy_id"""
_REPAIRABLE = ("missing_data", "missing_history", "runtime", "prior_live", "holdout_configuration")
# A return from real money is never an ordinary retry. The original
# gauntlet evidence must be verifiable and identical to the carried paper
# contract. Keep this predicate in the operator snapshot and the worker.
_RETURN_PROOF = """
    e.from_state IN ('live','live_graduated','deployed') AND e.actor='probation'
    AND EXISTS (SELECT 1 FROM strategy_probation p
                WHERE p.strategy_id=e.strategy_id AND p.state='demoted')
    AND EXISTS (
        SELECT 1 FROM strategy_events g WHERE g.strategy_id=e.strategy_id AND g.id=(
            SELECT MAX(h.id) FROM strategy_events h WHERE h.strategy_id=e.strategy_id
              AND h.id<e.id AND h.from_state='gauntlet' AND h.to_state='paper'
        ) AND CASE WHEN json_valid(g.details_json) AND json_valid(e.details_json) THEN
            json_type(g.details_json,'$.execution_validation.verified')='true' AND
            json_type(e.details_json,'$.execution_validation.verified')='true' AND
            json_type(g.details_json,'$.execution_validation.result_id')='text' AND
            length(trim(json_extract(g.details_json,'$.execution_validation.result_id')))>0 AND
            json_extract(g.details_json,'$.execution_validation.result_id')
                =json_extract(e.details_json,'$.execution_validation.result_id') AND
            json_type(g.details_json,'$.execution_validation.contract')='object' AND
            json_extract(g.details_json,'$.execution_validation.contract')
                =json_extract(e.details_json,'$.execution_validation.contract')
        END
    )
"""
# Bind a retry to exactly one held attempt, current strategy and admission.
# Keep the polled queue a single indexed projection, with no artifact reads.
_REVIEW = f"""
SELECT q.*, CASE WHEN q.status='held' AND q.reason_code IN {_REPAIRABLE!r}
    AND s.status IN ('paper','paper_trading')
    AND LOWER(TRIM(COALESCE(s.owner,'')))<>'system' THEN (
        SELECT json_array(s.stage,s.status,s.owner,s.type,s.runtime_type,s.symbol,s.timeframe,s.params,
                          s.source,s.source_ref,s.sandbox_only,s.compatible_regimes,
                          s.pinned_backtest_id,e.details_json,e.created_at)
        FROM strategy_events e WHERE e.id=q.admission_id AND e.strategy_id=s.id
          AND e.to_state='paper'
          AND ((q.reason_code<>'prior_live' AND e.from_state='gauntlet')
               OR (q.reason_code='prior_live' AND {_RETURN_PROOF}))
          AND CASE WHEN json_valid(e.details_json) THEN
              json_type(e.details_json,'$.execution_validation.verified')='true' AND
              json_type(e.details_json,'$.execution_validation.contract.engine_version')='integer' AND
              json_extract(e.details_json,'$.execution_validation.contract.engine_version') BETWEEN 1 AND :engine-1
              END
          AND e.id=(SELECT MAX(id) FROM strategy_events WHERE strategy_id=s.id AND from_state IS NOT to_state)
    ) END AS retry_snapshot
"""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _exists(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='paper_engine_revalidation'"
    ).fetchone() is not None


class _RetrySettings(NamedTuple):
    fingerprint: str
    saved_cutoff: str | None
    holdout_binding: str | None


def _holdout_review(policy: dict) -> tuple[str | None, str | None]:
    # Defaults serve a new installation. Deleting or disabling a damaged
    # policy cannot establish a repair for an attempt held on that policy.
    holdout = policy.get("forven:settings", {}).get("research_settings", {}).get("research_holdout")
    cutoff = protected_cutoff(holdout) if holdout else None
    if cutoff is None:
        return None, None
    date = cutoff.date().isoformat()
    return date, _fingerprint({"policy": holdout, "cutoff": date})


def _needs_cutoff_review(row: sqlite3.Row) -> bool:
    # Carry consent across intervening problems such as a missing data file.
    return row["reason_code"] == "holdout_configuration" or (
        "reviewed_holdout" in row.keys() and row["reviewed_holdout"] is not None
    )


def _retry_settings(conn: sqlite3.Connection) -> _RetrySettings | None:
    try:
        policy = _policy(conn, None)
        return _RetrySettings(_fingerprint(policy), *_holdout_review(policy))
    except (TypeError, ValueError, AttributeError):
        return None


def _retry_token(row: sqlite3.Row, settings: _RetrySettings | None) -> str | None:
    if (not settings or not row["retry_snapshot"] or row["status"] != "held"
            or row["reason_code"] not in _REPAIRABLE or row["lease"] or row["owner_json"]
            or not evidence_timestamp(row["stage_changed_at"])):
        return None
    binding = {"attempt": dict(row), "settings": settings.fingerprint}
    if _needs_cutoff_review(row):
        if not settings.saved_cutoff:
            return None
        binding["cutoff"] = settings.saved_cutoff
    return _fingerprint(binding)


def _item(row: sqlite3.Row, settings: _RetrySettings | None, *, manual: bool) -> dict[str, Any]:
    code = row["reason_code"] if row["reason_code"] in _CODES else "runtime"
    message, action = _CODES[code]
    token = _retry_token(row, settings)
    if code == "prior_live" and token:
        action = "Recheck the original verified configuration in paper. The live demotion stays in place."
    if token and _needs_cutoff_review(row) and settings:
        prefix = "" if code == "holdout_configuration" else f"{action} "
        action = f"{prefix}Review the restored cutoff of {settings.saved_cutoff} UTC before rechecking in paper."
    paused = manual and row["status"] in {"queued", "retry"}
    if paused:
        action = "Manual mode pauses automatic paper rechecks. Review System mode in Settings → Automation."
    return {
        **{key: row[key] for key in ("strategy_id", "status", "attempts", "next_attempt_at", "updated_at", "result_id")},
        "automatic_paused": paused,
        "reason_code": code, "message": message, "action": action, "retry_token": token,
    }


def state_by_strategy(
    conn: sqlite3.Connection, strategy_id: str | None = None,
) -> dict[str, dict[str, Any]]:
    """One projection per desk read. A read alone never initializes a queue."""
    if not _exists(conn):
        return {}
    where = " AND q.strategy_id=:sid" if strategy_id is not None else ""
    settings = _retry_settings(conn)
    manual = read_system_mode(conn) == MODE_MANUAL
    rows = conn.execute(_REVIEW + _ACTIVE + where, {"engine": BACKTEST_ENGINE_VERSION, "sid": strategy_id})
    return {row["strategy_id"]: _item(row, settings, manual=manual) for row in rows}


def overview(
    conn: sqlite3.Connection, limit: int = 50, offset: int = 0, status: PaperRevalidationStatus | None = None,
) -> dict[str, Any]:
    args = {"engine": BACKTEST_ENGINE_VERSION, "limit": min(250, max(1, limit)), "offset": max(0, offset),
            "status": status}
    counts = dict.fromkeys(_STATES, 0)
    items = []
    if _exists(conn):
        if not conn.in_transaction:
            conn.execute("BEGIN")
        for row in conn.execute("SELECT q.status, COUNT(*) n " + _ACTIVE + " GROUP BY q.status", args):
            counts[row["status"]] = row["n"]
        where = " AND q.status=:status" if status else ""
        settings = _retry_settings(conn)
        manual = read_system_mode(conn) == MODE_MANUAL
        rows = conn.execute(_REVIEW + _ACTIVE + where + _ORDER + " LIMIT :limit OFFSET :offset", args)
        items = [_item(row, settings, manual=manual) for row in rows]
    total = sum(counts.values())
    return {"engine_version": BACKTEST_ENGINE_VERSION, "counts": counts, "total": total,
            "filtered_total": counts[status] if status else total, "items": items}


def _ensure_review_column(conn: sqlite3.Connection) -> None:
    def present() -> bool:
        return any(r["name"] == "reviewed_holdout" for r in conn.execute("PRAGMA table_info(paper_engine_revalidation)"))

    if present():
        return
    try:
        conn.execute("ALTER TABLE paper_engine_revalidation ADD COLUMN reviewed_holdout TEXT")
    except sqlite3.OperationalError:
        # A first operator retry and scheduler discovery can overlap on upgrade.
        if not present():
            raise


def _recover_warmup_holds(conn: sqlite3.Connection) -> int:
    """Retry pre-fix whole-window holds once, including after an interrupted upgrade."""
    if not any(row["name"] == "replay_revision" for row in conn.execute("PRAGMA table_info(paper_engine_revalidation)")):
        conn.execute("ALTER TABLE paper_engine_revalidation ADD COLUMN replay_revision INTEGER NOT NULL DEFAULT 0")
    # Read the historical records outside the writer lock. Recheck ownership
    # on update and leave all other holds, leases and successful proofs alone.
    candidates = conn.execute(
        f"""SELECT q.strategy_id, q.admission_id, q.stage_changed_at, br.start_date, br.metrics_json
            FROM paper_engine_revalidation q
            JOIN strategies s ON s.id=q.strategy_id AND s.stage_changed_at IS q.stage_changed_at
            JOIN strategy_events e ON e.id=q.admission_id AND e.strategy_id=s.id
            JOIN backtest_results br ON br.strategy_id=s.id AND br.result_id=CASE WHEN json_valid(e.details_json)
                THEN json_extract(e.details_json,'$.execution_validation.result_id') END
            WHERE q.engine_version=? AND q.replay_revision=0 AND q.status='held' AND q.reason_code='missing_history'
              AND s.stage IN ('paper','paper_trading') AND {VISIBLE_BASELINE_SQL}
              AND CASE WHEN json_valid(br.config_json) THEN json_type(br.config_json,'$.whole_window')='true' END""",
        (BACKTEST_ENGINE_VERSION,),
    )
    # Legacy regime profit factors can contain Infinity, which SQLite rejects
    # as JSON. Use the replay reader and inspect only the empty warmup leg.
    rows = []
    for candidate in candidates:
        ins = (result_object(candidate["metrics_json"]) or {}).get("in_sample")
        if (isinstance(ins, dict) and ins.get("total_trades") == 0 and candidate["start_date"]
                and ins.get("start_date") == candidate["start_date"] and ins.get("end_date")):
            rows.append((candidate["strategy_id"], candidate["admission_id"], candidate["stage_changed_at"]))
    recovered = 0
    for i in range(0, len(rows), 64):
        now = _now().isoformat()
        conn.execute("BEGIN IMMEDIATE")
        result = conn.executemany(
            """UPDATE paper_engine_revalidation SET status='queued', reason_code='queued',
                      replay_revision=1, queued_at=?, updated_at=?, attempts=0
               WHERE strategy_id=? AND engine_version=? AND admission_id=? AND stage_changed_at IS ?
                 AND replay_revision=0 AND status='held' AND reason_code='missing_history'""",
            [(now, now, sid, BACKTEST_ENGINE_VERSION, admission, changed)
             for sid, admission, changed in rows[i:i + 64]],
        )
        recovered += result.rowcount
        conn.commit()
    return recovered


def discover(conn: sqlite3.Connection) -> int:
    """Enqueue the last actual admission only. A new paper stint supersedes an old one."""
    conn.execute(_SCHEMA)
    _ensure_review_column(conn)
    inserted = _recover_warmup_holds(conn)
    rows = conn.execute(
        """SELECT s.id, s.stage_changed_at, e.id AS admission_id,
                  e.from_state IN ('live','live_graduated','deployed') AS demoted
           FROM strategies s JOIN strategy_events e ON e.id=(
               SELECT id FROM strategy_events WHERE strategy_id=s.id AND to_state='paper'
               AND from_state<>to_state ORDER BY id DESC LIMIT 1)
           LEFT JOIN paper_engine_revalidation q ON q.strategy_id=s.id AND q.engine_version=:engine
           WHERE s.stage IN ('paper','paper_trading')
             AND (q.admission_id IS NOT e.id OR q.stage_changed_at IS NOT s.stage_changed_at)
             AND (e.from_state IN ('live','live_graduated','deployed') OR CASE WHEN json_valid(e.details_json) THEN
              json_type(e.details_json,'$.execution_validation.verified')='true' AND
              json_type(e.details_json,'$.execution_validation.contract.engine_version')='integer' AND
              json_extract(e.details_json,'$.execution_validation.contract.engine_version')<>:engine END)
           ORDER BY e.id, s.id""", {"engine": BACKTEST_ENGINE_VERSION},
    ).fetchall()
    for i in range(0, len(rows), 64):
        now = _now().isoformat()
        conn.execute("BEGIN IMMEDIATE")
        result = conn.executemany(
            """INSERT INTO paper_engine_revalidation
               (strategy_id, engine_version, admission_id, stage_changed_at, status, reason_code, queued_at, updated_at)
               SELECT ?, ?, ?, ?, ?, ?, ?, ? WHERE EXISTS (
                 SELECT 1 FROM strategies WHERE id=? AND stage IN ('paper','paper_trading')
                   AND stage_changed_at IS ?)
               ON CONFLICT(strategy_id,engine_version) DO UPDATE SET
                 admission_id=excluded.admission_id, stage_changed_at=excluded.stage_changed_at,
                 status=excluded.status, reason_code=excluded.reason_code, attempts=0, next_attempt_at=NULL,
                 queued_at=excluded.queued_at, updated_at=excluded.updated_at,
                 lease=NULL, owner_json=NULL, result_id=NULL, reviewed_holdout=NULL
               WHERE excluded.admission_id > paper_engine_revalidation.admission_id""",
            [(r["id"], BACKTEST_ENGINE_VERSION, r["admission_id"], r["stage_changed_at"],
              "held" if r["demoted"] else "queued", "prior_live" if r["demoted"] else "queued", now, now,
              r["id"], r["stage_changed_at"]) for r in rows[i:i + 64]],
        )
        inserted += result.rowcount
        conn.commit()
    return inserted


_DB = Callable[[], AbstractContextManager[sqlite3.Connection]]
_Key = Callable[[str, str], str]
_VerifyTests = Callable[[dict | None, set[str], dict], bool]
_BUDGET = 900
_MAX_FAILURES = 3
_PASS_LOCK = threading.Lock()
_POLICY_KEYS = ("forven:settings", "forven:pipeline_thresholds", "forven:pipeline:settings")
_RESEARCH_KEYS = {
    "backtest_duration_days", "default_leverage", "backtest_initial_capital", "data_engine",
    "backtest_fee_bps", "backtest_slippage_bps", "backtest_include_funding",
    "backtest_data_venue", "backtest_stage_durations", "data_engine_settings",
}
_TESTS = {"walk_forward", "monte_carlo", "param_jitter", "cost_stress", "regime_split"}


class RetryConflict(ValueError):
    """The requested held attempt is no longer safe to queue."""


class RetryNotFound(LookupError):
    """The requested strategy has no active paper recheck."""


def _retry_inputs(conn: sqlite3.Connection, sid: str, token: str, divergence_key: _Key) -> dict:
    if not _exists(conn):
        raise RetryNotFound("No paper recheck exists for this strategy.")
    row = conn.execute(
        _REVIEW + _ACTIVE + " AND q.strategy_id=:sid", {"engine": BACKTEST_ENGINE_VERSION, "sid": sid},
    ).fetchone()
    if not row:
        raise RetryNotFound("No current paper recheck exists for this strategy.")
    settings = _retry_settings(conn)
    if not token or not settings or token != _retry_token(row, settings):
        raise RetryConflict("The paper recheck changed or cannot be retried. Refresh the queue.")
    claim = dict(row)
    if _needs_cutoff_review(row):
        claim["reviewed_holdout"] = settings.holdout_binding
    inputs, blocked = _inputs(conn, claim, divergence_key)
    if blocked:
        raise RetryConflict(_CODES[blocked][0])
    # An operator-dismissed, completed backtest from a previous admission
    # cannot own this one. Missing times, claims and active work still block.
    # On a restored paper book stage_changed_at can be the first paper
    # timestamp. The verified transition identified by this claim owns it now.
    admitted = evidence_timestamp(inputs["admitted_at"])
    fields = {entry[1] for entry in conn.execute("PRAGMA table_info(agent_tasks)")}
    unclaimed = "claim_token IS NULL AND claim_expires_at IS NULL" if {
        "claim_token", "claim_expires_at"
    } <= fields else "0"
    if conn.execute(
        f"""SELECT 1 FROM gauntlet_workflows WHERE strategy_id=:sid
              AND status NOT IN ('passed','cancelled','failed_gate')
           UNION ALL SELECT 1 FROM agent_tasks WHERE strategy_id=:sid
              AND status IN ('pending','queued','running','in_progress','paused_manual','blocked')
              AND CASE WHEN status='blocked' AND type='backtest' AND dismissed_by='operator'
                        AND julianday(created_at)<=julianday(completed_at)
                        AND julianday(completed_at)<=julianday(dismissed_at)
                        AND julianday(dismissed_at)<julianday(:admitted)
                        AND retry_at IS NULL AND {unclaimed}
                       THEN 0 ELSE 1 END
           LIMIT 1""", {"sid": sid, "admitted": inputs["admitted_at"] if admitted and admitted <= _now() else None},
    ).fetchone():
        raise RetryConflict("Review outstanding work before retrying the paper check.")
    return inputs


def retry_held(
    db: _DB, strategy_id: str, token: str, *, divergence_key: _Key,
    paper_review: Callable[[sqlite3.Connection, str], str | None],
) -> None:
    """Queue only the reviewed attempt. The regular worker still owns the replay."""
    with db() as conn:
        conn.execute("BEGIN")
        inputs = _retry_inputs(conn, strategy_id, token, divergence_key)
        strategy = dict(conn.execute("SELECT * FROM strategies WHERE id=?", (strategy_id,)).fetchone())
    # Check the approved implementation outside the writer, exactly as in
    # _process_one. The engine override is never stored or used as evidence.
    if contract_error(strategy, {**inputs["contract"], "engine_version": BACKTEST_ENGINE_VERSION}):
        raise RetryConflict(_CODES["strategy_changed"][0])
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = _retry_inputs(conn, strategy_id, token, divergence_key)
        if _fingerprint(current) != _fingerprint(inputs) or not paper_review(conn, strategy_id):
            raise RetryConflict("Review the current settings, approvals and outstanding positions before retrying.")
        now = _now().isoformat()
        # Preserve the attempt count. An operator retry of an exhausted
        # runtime failure must not silently grant a fresh automatic budget.
        _ensure_review_column(conn)
        changed = conn.execute(
            """UPDATE paper_engine_revalidation SET status='queued', reason_code='queued',
                      queued_at=?, updated_at=?, next_attempt_at=NULL, result_id=NULL, reviewed_holdout=?
               WHERE strategy_id=? AND engine_version=? AND admission_id=? AND status='held'""",
            (now, now, current.get("reviewed_holdout"), strategy_id, BACKTEST_ENGINE_VERSION, current["admission_id"]),
        )
        if changed.rowcount != 1:
            raise RetryConflict("The paper recheck changed. Refresh the queue.")


def _reschedule(conn: sqlite3.Connection, claim: dict, code: str, result_id: str | None = None) -> None:
    now = _now()
    waiting = code in {"open_position", "policy_changed", "validation_pending"}
    failures = max(0, claim["attempts"] - int(waiting))
    status = "passed" if code == "passed" else "held"
    due = None
    if waiting or (code == "runtime" and failures < _MAX_FAILURES):
        status = "retry"
        minutes = 5 if code == "open_position" else 2 ** min(failures, 5)
        due = (now + timedelta(minutes=minutes)).isoformat()
    conn.execute(
        """UPDATE paper_engine_revalidation SET status=?,reason_code=?,next_attempt_at=?,
                  updated_at=?,attempts=?,result_id=?,lease=NULL,owner_json=NULL
           WHERE strategy_id=? AND engine_version=? AND status='running' AND lease=?""",
        (status, code, due, now.isoformat(), failures, result_id,
         claim["strategy_id"], BACKTEST_ENGINE_VERSION, claim["lease"]),
    )


def _position_open(conn: sqlite3.Connection, sid: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM trades WHERE status='OPEN' AND (strategy_id=? OR strategy=?) LIMIT 1", (sid, sid),
    ).fetchone() is not None


def claim_next(conn: sqlite3.Connection, *, pass_id: str | None = None, scheduled: bool = False) -> dict | None:
    """Only two workers from the same locked pass may share a profile."""
    engine = BACKTEST_ENGINE_VERSION
    now = _now().isoformat()
    owner: dict[str, Any] = dict(process_owner())
    if pass_id:
        owner["pass_id"] = pass_id
    peers = 0
    conn.execute("BEGIN IMMEDIATE")
    # A mode change and a new claim use the same writer lock. An already
    # claimed replay can finish, even when another claim is now prohibited.
    if scheduled and read_system_mode(conn) == MODE_MANUAL:
        conn.rollback()
        return None
    for row in conn.execute(
        "SELECT * FROM paper_engine_revalidation WHERE status='running' AND engine_version=?", (engine,),
    ).fetchall():
        previous = result_object(row["owner_json"]) or {}
        # _PASS_LOCK spans both workers through publication. Only a prior
        # local pass can be abandoned after a failed write, never our peer.
        local = bool(pass_id) and previous.get("owner_pid") == owner["owner_pid"]
        if local and previous.get("pass_id") == pass_id:
            peers += 1
            if peers == 2:
                conn.rollback()
                return None
            continue
        if not local and owner_is_alive(previous, max_age=_BUDGET + 60):
            conn.rollback()
            return None
        _reschedule(conn, dict(row), "open_position" if _position_open(conn, row["strategy_id"]) else "runtime")
    chosen = conn.execute(
        "SELECT q.* " + _ACTIVE + """
        AND (q.status='queued' OR (q.status='retry' AND q.next_attempt_at<=:now))
        ORDER BY COALESCE(q.next_attempt_at,q.queued_at),q.admission_id,q.strategy_id LIMIT 1""",
        {"now": now, "engine": engine},
    ).fetchone()
    if not chosen:
        conn.commit()
        return None
    lease = uuid4().hex
    conn.execute(
        """UPDATE paper_engine_revalidation SET status='running', reason_code='running',
              next_attempt_at=NULL, attempts=attempts+1, updated_at=?, lease=?, owner_json=?, replay_revision=1
           WHERE strategy_id=? AND engine_version=?""",
        (now, lease, json.dumps(owner), chosen["strategy_id"], engine),
    )
    conn.commit()
    return {**dict(chosen), "attempts": chosen["attempts"] + 1, "lease": lease}


def _policy(conn: sqlite3.Connection, key: str | None) -> dict:
    """Never copy the profile or its provider credentials into a replay."""
    policy = {}
    for raw in conn.execute("SELECT key,value FROM kv WHERE key IN (?,?,?,?)", (*_POLICY_KEYS, key)):
        value = result_object(raw["value"])
        if raw["key"] == "forven:settings" and (value is None or raw["value"] in (None, "")):
            raise HoldoutConfigurationError(UNREADABLE_POLICY)
        if value is None:
            raise ValueError("Malformed policy")
        if raw["key"] == "forven:settings":
            research = value.get("research_settings", {})
            # Only an absent override inherits the default. Validate the
            # stored section before reducing it to the private worker's keys.
            if not isinstance(research, dict) or not isinstance(research.get("research_holdout", {}), dict):
                raise HoldoutConfigurationError(UNREADABLE_POLICY)
            protected_cutoff(research.get("research_holdout", {}))
            value = {k: v for k, v in value.items() if k in _RESEARCH_KEYS}
            value["research_settings"] = {
                k: v for k, v in research.items() if k in {"research_holdout", "data_engine", "data_quality"}
            }
        policy[raw["key"]] = value
    return policy


def _post_admission_cleanup(
    conn: sqlite3.Connection, workflow: sqlite3.Row, validation: dict,
) -> bool:
    """Distinguish the scheduler retiring a finished handoff from cancelling research.

    Some historical approvals moved the strategy to paper before the workflow
    recorded its last step. The ownership sweep then cancelled that workflow.
    Never reopen it, and never treat a manually cancelled run as an admission.
    """
    if workflow["status"] != "cancelled":
        return False
    details = result_object(workflow["error_json"]) or {}
    expected = "strategy reached operator-owned stage (paper/live); gauntlet workflow cancelled"
    cancelled = evidence_timestamp(workflow["cancelled_at"])
    if (not cancelled or details.get("actor") != "gauntlet_sweep"
            or str(details.get("reason") or "").rstrip(".") != expected):
        return False
    audit = conn.execute(
        """SELECT e.created_at,e.payload_json FROM gauntlet_events e
           JOIN gauntlet_steps st ON st.workflow_id=e.workflow_id
           WHERE e.workflow_id=? AND e.event_type='workflow_cancelled'
             AND st.step_key='confirmation_backtest' AND st.status='passed' AND st.result_id=?
           ORDER BY e.id DESC LIMIT 1""",
        (workflow["id"], validation["result_id"]),
    ).fetchone()
    if (not audit or evidence_timestamp(audit["created_at"]) != cancelled
            or result_object(audit["payload_json"]) != details):
        return False
    # A later return to paper may repeat the same approved confirmation. Require
    # the original authorization to predate the cleanup as well as today's book.
    for event in conn.execute(
        """SELECT details_json,created_at FROM strategy_events
           WHERE strategy_id=? AND to_state='paper' AND from_state<>to_state ORDER BY id DESC""",
        (workflow["strategy_id"],),
    ):
        when = evidence_timestamp(event["created_at"])
        if when is None or when > cancelled:
            continue
        accepted = (result_object(event["details_json"]) or {}).get("execution_validation")
        if (isinstance(accepted, dict) and accepted.get("verified") is True
                and accepted.get("result_id") == validation["result_id"]
                and accepted.get("contract") == validation["contract"]):
            return True
    return False


def _selection_history(
    conn: sqlite3.Connection, strategy_id: str, confirmation_result_id: str,
) -> tuple[str, int] | None:
    """Bind the approved confirmation, its optimizer and previously recorded decisions.

    A corrected trial window or verdict can keep both the same row ID and
    the same trial count. Compare content at preflight, replay and commit.
    Only the digest crosses the process boundary.
    """
    profiles = execution_profile_trials(conn, strategy_id, confirmation_result_id)
    if profiles is None:
        return None
    digest = hashlib.sha256(json.dumps(profiles).encode())
    for row in conn.execute(
        """SELECT br.result_id, br.result_type, br.symbol, br.timeframe, br.start_date, br.end_date,
                  br.metrics_json, br.config_json, br.created_at, br.deleted_at, trash.result_id, trash.deleted_at
           FROM backtest_results br LEFT JOIN backtest_result_trash trash ON trash.result_id=br.result_id
           WHERE br.strategy_id=? AND (br.result_id=? OR LOWER(TRIM(br.result_type)) IN ('optimization','holdout'))
           ORDER BY br.rowid""", (strategy_id, confirmation_result_id),
    ):
        digest.update(json.dumps(tuple(row), default=str, separators=(",", ":")).encode())
    for row in conn.execute(
        """SELECT w.id, w.definition_version, c.status, o.result_id, o.status
           FROM gauntlet_workflows w JOIN gauntlet_steps c ON c.workflow_id=w.id
           LEFT JOIN gauntlet_steps o ON o.workflow_id=w.id AND o.step_key='validation_optimization'
           WHERE w.strategy_id=? AND c.step_key='confirmation_backtest' AND c.result_id=?
           ORDER BY w.definition_version, w.id""", (strategy_id, confirmation_result_id),
    ):
        digest.update(json.dumps(tuple(row), separators=(",", ":")).encode())
    return digest.hexdigest(), profiles


def _inputs(conn: sqlite3.Connection, claim: dict, divergence_key: _Key) -> tuple[dict, str | None]:
    """A read-only preflight, repeated in the compare-and-append transaction."""
    sid = claim["strategy_id"]
    row = conn.execute(
        """SELECT s.*, e.id AS admission, e.from_state AS admission_from, e.details_json, e.created_at AS admitted_at
           FROM strategies s JOIN strategy_events e ON e.id=(
               SELECT id FROM strategy_events WHERE strategy_id=s.id AND to_state='paper'
                AND from_state<>to_state ORDER BY id DESC LIMIT 1)
           WHERE s.id=? AND s.stage IN ('paper','paper_trading') AND s.stage_changed_at IS ?""",
        (sid, claim["stage_changed_at"]),
    ).fetchone()
    if (not row or row["admission"] != claim["admission_id"]
            or str(row["status"] or "").strip().lower() not in _PAPER):
        return {}, "strategy_changed"
    if _position_open(conn, sid):
        return {}, "open_position"
    if conn.execute(
        """SELECT 1 FROM approvals WHERE target_type='strategy' AND target_id=?
                  AND status IN ('pending','pending_approval','running')
           UNION ALL SELECT 1 FROM strategy_probation WHERE strategy_id=? AND state<>'demoted'
           LIMIT 1""", (sid, sid),
    ).fetchone():
        return {}, "operator_review"
    if row["admission_from"] in {"live", "deployed", "live_graduated"} and not conn.execute(
        f"SELECT 1 FROM strategy_events e WHERE e.id=? AND e.strategy_id=? AND {_RETURN_PROOF}",
        (row["admission"], sid),
    ).fetchone():
        return {}, "prior_live"
    validation = (result_object(row["details_json"]) or {}).get("execution_validation") or {}
    old = validation.get("contract") or {}
    previous = old.get("engine_version")
    if (validation.get("verified") is not True or type(previous) is not int
            or not 0 < previous < BACKTEST_ENGINE_VERSION):
        return {}, "engine_changed"
    original = conn.execute(
        f"""SELECT br.result_id, br.config_json, br.metrics_json, br.start_date, br.end_date
            FROM backtest_results br WHERE br.result_id=? AND br.strategy_id=?
              AND {VISIBLE_BASELINE_SQL}""", (validation.get("result_id"), sid),
    ).fetchone()
    if not original or not original["start_date"] or not original["end_date"]:
        return {}, "missing_history"
    cfg, metrics = result_object(original["config_json"]), result_object(original["metrics_json"])
    if (not metrics or not cfg or is_nonresult_validation_row(metrics, cfg)
            or cfg.get("execution_contract") != old or cfg.get("engine_version", previous) != previous):
        return {}, "missing_history"
    key = divergence_key(row["symbol"], row["timeframe"])
    try:
        policy = _policy(conn, key)
        if claim.get("reviewed_holdout") is not None:
            cutoff, binding = _holdout_review(policy)
            if not cutoff or binding != claim["reviewed_holdout"]:
                return {}, "holdout_configuration"
            # The scratch worker must not roll to another quarter while the
            # approved replay is running. This projection never writes settings.
            policy["forven:settings"]["research_settings"]["research_holdout"].update(roll="manual", cutoff=cutoff)
    except HoldoutConfigurationError:
        return {}, "holdout_configuration"
    except (ValueError, AttributeError):
        return {}, "operator_review"
    if conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name IN ('gauntlet_workflows','gauntlet_steps')",
    ).fetchone()[0] != 2:
        return {}, "missing_history"
    workflow = conn.execute(
        "SELECT id,strategy_id,status,error_json,cancelled_at FROM gauntlet_workflows "
        "WHERE strategy_id=? ORDER BY definition_version DESC LIMIT 1",
        (sid,),
    ).fetchone()
    if workflow and workflow["status"] != "passed" and not _post_admission_cleanup(conn, workflow, validation):
        if workflow["status"] in {"failed_gate", "cancelled", "blocked_operator"}:
            return {}, "operator_review"
        return {}, "validation_pending"
    for artifact, job in validation_artifacts(conn, sid, None, summary_only=True):
        if (validation_job_status(result_object(artifact["metrics_json"]), job) in VALIDATION_PENDING_STATUSES
                and validation_placeholder_current(artifact["created_at"], policy.get("forven:pipeline_thresholds"))):
            return {}, "validation_pending"
    # Row counts alone cannot detect corrections to a completed search.
    history = _selection_history(conn, sid, original["result_id"])
    if history is None:
        return {}, "missing_history"
    out = metrics.get("out_of_sample") or metrics
    ins = metrics.get("in_sample") or {}
    if not isinstance(out, dict) or not isinstance(ins, dict):
        return {}, "missing_history"
    if cfg.get("whole_window") is True:
        dated = ins.get("start_date") is not None or ins.get("end_date") is not None
        if ins.get("total_trades", None if dated else 0) != 0:
            return {}, "missing_history"
    return {
        "strategy_id": sid, "admission_id": claim["admission_id"], "snapshot": strategy_snapshot(dict(row)),
        "admitted_at": row["admitted_at"],
        "implementation": _fingerprint({k: row[k] for k in ("source", "source_ref", "sandbox_only", "compatible_regimes")}),
        "oos_start": out.get("start_date"), "oos_end": out.get("end_date"),
        "is_start": ins.get("start_date"), "is_end": ins.get("end_date"),
        "result_id": original["result_id"], "contract": old, "policy": policy,
        **({"reviewed_holdout": claim["reviewed_holdout"]} if claim.get("reviewed_holdout") is not None else {}),
        "selection_digest": history[0],
        "start": original["start_date"], "end": original["end_date"],
        "as_of": cfg.get("as_of"), "whole_window": cfg.get("whole_window") is True,
    }, None


def _fingerprint(inputs: dict) -> str:
    return hashlib.sha256(json.dumps(inputs, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _result_stamp(row: sqlite3.Row) -> str:
    return _fingerprint({name: row[name] for name in (
        "result_id", "strategy_id", "symbol", "timeframe", "result_type",
        "metrics_json", "config_json", "start_date", "end_date", "created_at",
    )})


def _published_results() -> Path:
    override = os.environ.get("FORVEN_REPO_RESULTS_DIR", "").strip()
    return Path(override).absolute() if override else Path(__file__).resolve().parents[1] / "data/results"


def _replay_manifest(row: sqlite3.Row) -> dict[str, str]:
    """A cached confirmation needs the complete ledgers of its own publisher."""
    from forven.result_artifacts import safe_result_artifact_key
    from forven.scored_artifacts import verified_files

    if row["result_type"] != "backtest" or safe_result_artifact_key(row["result_id"]) != row["result_id"]:
        raise ValueError("Invalid replay confirmation")
    config = result_object(row["config_json"])
    metrics = result_object(row["metrics_json"])
    if not config or not metrics:
        raise ValueError("Unreadable replay confirmation")
    files = verified_files(row["strategy_id"], row, config, metrics, None)
    if set(files) != {"trades", "trades_is", "equity"}:
        raise ValueError("Incomplete replay ledgers")
    return files


def _reused_current(conn: sqlite3.Connection, sid: str, proof: dict, *, accepted: dict | None = None) -> bool:
    stamps = proof.get("reused", {})
    if not stamps:
        return True
    if not isinstance(stamps, dict) or len(stamps) > 6:
        return False
    rows = conn.execute(
        f"""SELECT br.* FROM backtest_results br WHERE br.strategy_id=? AND {VISIBLE_EVIDENCE_SQL}
            AND br.result_id IN ({','.join('?' for _ in stamps)})""", (sid, *stamps),
    ).fetchall()
    if {r["result_id"]: _result_stamp(r) for r in rows} != stamps:
        return False
    from forven.gauntlet.portfolio_series import FileRevision
    from forven.scored_artifacts import acceptance

    for row in rows:
        if (row["result_type"] == "backtest") != (row["result_id"] == proof["result_id"]):
            return False
        if row["result_type"] != "backtest":
            continue
        try:
            results = _published_results()
            sources = [
                FileRevision.inspect(str(results / f"{row['result_id']}_{suffix}.json"), digest)
                for suffix, digest in _replay_manifest(row).items()
            ]
            for source in sources:
                source.check_unchanged()
            if accepted is not None:
                accepted.update(acceptance(json.loads(row["config_json"])))
        except (OSError, TypeError, ValueError, RecursionError):
            return False
    return True


def _result_reference(value: object) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 128 and value.strip() == value and value.isprintable()


def _verified(inputs: dict, proof: dict, verify_tests: _VerifyTests) -> bool:
    from forven.paper_door import recorded_tests

    required = proof.get("required")
    tests = proof.get("tests")
    contract = proof.get("contract")
    thresholds = inputs["policy"].get("forven:pipeline_thresholds")
    if not (
        proof.get("admitted") is True and proof.get("fingerprint") == _fingerprint(inputs)
        and _result_reference(proof.get("result_id"))
        and proof["result_id"] != inputs["result_id"]
        and isinstance(contract, dict) and contract == {**inputs["contract"], "engine_version": BACKTEST_ENGINE_VERSION}
        and isinstance(required, list) and required and all(isinstance(k, str) for k in required)
        and len(set(required)) == len(required)
        and isinstance(tests, dict) and set(required) <= tests.keys() <= _TESTS
        and verify_tests(thresholds, set(required), tests)
    ):
        return False
    seen = {inputs["result_id"], proof["result_id"]}
    advisory = recorded_tests(thresholds)
    for name, test in tests.items():
        if (not isinstance(test, dict) or test.get("engine_version") != BACKTEST_ENGINE_VERSION
                or test.get("measured") is not True or not _result_reference(test.get("result_id"))
                or test["result_id"] in seen):
            return False
        seen.add(test["result_id"])
        verdict = test.get("verdict")
        if verdict == "FAIL" and (name not in required or name in advisory):
            continue
        if verdict == "NOT_APPLICABLE" and name == "param_jitter":
            continue
        if verdict != "PASS":
            return False
    return True


def finish(
    conn: sqlite3.Connection, claim: dict, inputs: dict, proof: dict, divergence_key: _Key, verify_tests: _VerifyTests,
) -> str:
    """Late or superseded replay cannot change stage, allocation, pins, or live evidence."""
    sid = claim["strategy_id"]
    code = proof.get("reason_code")
    code = code if code in _CODES and code not in {"queued", "running"} else "runtime"
    if code == "passed":
        if not inputs or not _verified(inputs, proof, verify_tests):
            code = "unverified_test"
        else:
            # Compute the source digest outside the SQLite writer lock.
            row = conn.execute("SELECT * FROM strategies WHERE id=?", (sid,)).fetchone()
            if not row or contract_error(dict(row), proof["contract"]):
                code = "strategy_changed"
    conn.execute("BEGIN IMMEDIATE")
    current = conn.execute(
        """SELECT * FROM paper_engine_revalidation WHERE strategy_id=? AND engine_version=?
           AND admission_id=? AND status='running' AND lease=?""",
        (sid, BACKTEST_ENGINE_VERSION, claim["admission_id"], claim["lease"]),
    ).fetchone()
    if not current or dict(current).get("reviewed_holdout") != claim.get("reviewed_holdout"):
        conn.rollback()
        return "superseded"
    result = None
    if code == "passed":
        new, blocked = _inputs(conn, claim, divergence_key)
        # A private-only report cannot identify any file in this profile.
        # Keep a cached report bound even if its ID is reused later.
        accepted = {"scored_binding": None}
        if blocked:
            code = blocked
        elif new["snapshot"] != inputs["snapshot"]:
            code = "strategy_changed"
        elif _fingerprint(new) != _fingerprint(inputs) or not _reused_current(conn, sid, proof, accepted=accepted):
            code = "policy_changed"
        else:
            result = proof["result_id"]
            details = {
                "event": _ACTOR, "admission_id": claim["admission_id"], "original_result_id": inputs["result_id"],
                "stage_changed_at": claim["stage_changed_at"], "fingerprint": proof["fingerprint"],
                "tests": proof["tests"], "required": proof["required"],
                # The private report disappears with the scratch profile. Retain
                # the observed duration beside its full-sample trade comparison.
                "replay_start": inputs["start"], "replay_end": inputs["end"],
                "reused": proof.get("reused", {}), "comparisons": proof.get("comparisons", []),
                "execution_validation": {"verified": True, "scope": "paper_only", **accepted,
                                         "contract": proof["contract"], "result_id": result},
            }
            if inputs.get("reviewed_holdout"):
                details["reviewed_holdout"] = inputs["reviewed_holdout"]
                research = inputs["policy"]["forven:settings"]["research_settings"]
                details["reviewed_cutoff"] = research["research_holdout"]["cutoff"]
            conn.execute(
                """INSERT INTO strategy_events(strategy_id,from_state,to_state,actor,reason,details_json)
                   VALUES (?,'paper','paper',?,?,?)""",
                (sid, _ACTOR, _CODES["passed"][0], json.dumps(details, allow_nan=False)),
            )
    _reschedule(conn, claim, code, result)
    conn.commit()
    return code


def replay_activity(conn: sqlite3.Connection, strategy_id: str) -> tuple[datetime, float] | None:
    """When did an executable paper-only replay resume, and how often did it trade?

    This is an inactivity reference only. It cannot supply a promotion report
    or a return sample for the sequential test.
    """
    from forven.paper_pool import expected_trade_gap_days
    from forven.strategies.execution_contract import execution_binding

    event = conn.execute(
        """SELECT created_at, details_json FROM strategy_events
           WHERE strategy_id=? AND actor=? AND from_state='paper' AND to_state='paper'
           ORDER BY id DESC LIMIT 1""", (strategy_id, _ACTOR),
    ).fetchone()
    if not event:
        return None
    row = conn.execute("SELECT * FROM strategies WHERE id=?", (strategy_id,)).fetchone()
    if not row or row["stage"] not in _PAPER:
        return None
    current, error = execution_binding(dict(row), read_conn=conn)
    details = result_object(event["details_json"]) or {}
    validation = result_object(details.get("execution_validation")) or {}
    if (error or current.get("paper_only") is not True or not current.get("result_id")
            or validation.get("result_id") != current["result_id"] or validation.get("scope") != "paper_only"
            or details.get("stage_changed_at") != row["stage_changed_at"]):
        return None
    resumed = evidence_timestamp(event["created_at"])
    admitted = evidence_timestamp(row["stage_changed_at"])
    start, end = evidence_timestamp(details.get("replay_start")), evidence_timestamp(details.get("replay_end"))
    comparisons = details.get("comparisons")
    if (not resumed or not admitted or not start or not end or admitted > resumed
            or not start < end <= resumed or not isinstance(comparisons, list)):
        return None
    samples = [c for c in comparisons if isinstance(c, dict) and c.get("metric") == "trades"]
    if len(samples) != 1 or samples[0].get("passed") is not True or samples[0].get("unit") != "trades":
        return None
    count = samples[0].get("current")
    if type(count) not in (int, float) or not 0 < count <= 2**53 or int(count) != count:
        return None
    gap = expected_trade_gap_days(count, (end - start).total_seconds() / 86400)
    return (resumed, gap) if gap else None


def _run_isolated(inputs: dict, source: str, data_dir: Path, retain_to: Path | None = None) -> dict:
    """Use the installed interpreter, a clean home, and only local market history."""
    with TemporaryDirectory(prefix="forven-paper-check-") as directory:
        home = Path(directory).resolve()
        request = home / "request.json"
        response = home / "response.json"
        launch_id = uuid4().hex
        request.write_text(json.dumps({
            "inputs": inputs, "source": source, "results": str(_published_results()), "launch_id": launch_id,
        }, allow_nan=False), encoding="utf-8")
        env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR", "LANG", "LC_ALL") if k in os.environ}
        env.update(
            HOME=str(home), USERPROFILE=str(home), FORVEN_HOME=str(home),
            FORVEN_DATA_DIR=str(data_dir.resolve()), FORVEN_REPO_RESULTS_DIR=str(home / "results"),
            # Nested backtest workers must also leave the input lake untouched.
            FORVEN_REPLAY_READ_ONLY="1",
            FORVEN_EXECUTION_MODE="paper", FORVEN_BIND_HOST="127.0.0.1",
            PYTHONPATH=str(Path(__file__).resolve().parents[1]), PYTHONDONTWRITEBYTECODE="1",
            # A private Python process otherwise owns a second, independent
            # default four-way subprocess pool. Serialize its nested reruns.
            FORVEN_BACKTEST_SUBPROCESS_BUDGET="1", FORVEN_ROBUSTNESS_MAX_WORKERS="1",
            FORVEN_OPTIMIZATION_MAX_WORKERS="1",
            OPENBLAS_NUM_THREADS="1", NUMEXPR_NUM_THREADS="1", OMP_NUM_THREADS="1", MKL_NUM_THREADS="1",
            START_DAEMON="0", START_BOT="0", FORVEN_PAPER_REPLAY_ID=launch_id, TMPDIR=str(home), TEMP=str(home), TMP=str(home),
        )
        child = subprocess.Popen(
            [sys.executable, "-m", "forven.paper_replay"], cwd=home, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=os.name != "nt",
            creationflags=getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0),
        )
        try:
            code = child.wait(timeout=_BUDGET)
        except subprocess.TimeoutExpired:
            try:
                for descendant in psutil.Process(child.pid).children(recursive=True):
                    try:
                        descendant.kill()
                    except psutil.Error:
                        pass
            except psutil.Error:
                pass
            child.kill()
            child.wait(timeout=10)
            return {"reason_code": "runtime"}
        if code or not response.is_file() or response.stat().st_size > 1024 * 1024:
            return {"reason_code": "runtime"}
        proof = result_object(response.read_text(encoding="utf-8")) or {"reason_code": "runtime"}
        if retain_to is not None and proof.get("reason_code") in ("comparison", "passed") and proof.get("result_id") not in (proof.get("reused") or {}):
            from forven.gauntlet.peer_replay import retain

            try:
                proof["comparison"] = retain(home, proof["result_id"], retain_to)
            except (KeyError, ValueError, TypeError, OSError, sqlite3.Error):
                # Comparison retention is never an execution decision.
                log.warning("Unable to retain comparison ledgers for %s", inputs.get("strategy_id"), exc_info=True)
                if proof["reason_code"] == "comparison":
                    raise
        return proof


def _process_one(
    db: _DB, data_dir: Path, divergence_key: _Key, verify_tests: _VerifyTests, register: Callable[[], None],
    pass_id: str, peer_replays: PeerReplay | None = None, scheduled: bool = False,
) -> bool:
    from forven.gauntlet.peer_replay import directory

    with db() as conn:
        claim = claim_next(conn, pass_id=pass_id, scheduled=scheduled)
    if not claim:
        return False
    inputs = {}
    try:
        with db() as conn:
            conn.execute("BEGIN")
            inputs, code = _inputs(conn, claim, divergence_key)
            source = conn.execute("PRAGMA database_list").fetchone()["file"]
            comparison_dir = directory(conn) if peer_replays else None
            if not code:
                row = conn.execute("SELECT * FROM strategies WHERE id=?", (claim["strategy_id"],)).fetchone()
        if not code:
            # The scheduler can start before the scanner performs discovery.
            # Wait outside SQLite for the registry's serialized startup scan.
            register()
            # Preflight ignores only engine generation. This adjusted copy
            # is never evidence and is never stored or passed to the replay.
            if not row or contract_error(dict(row), {**inputs["contract"], "engine_version": BACKTEST_ENGINE_VERSION}):
                code = "strategy_changed"
            elif claim.get("reviewed_holdout") is not None:
                with db() as conn:
                    settings = _retry_settings(conn)
                    if not settings or settings.holdout_binding != claim["reviewed_holdout"]:
                        code = "holdout_configuration"
        proof = {"reason_code": code} if code else _run_isolated(inputs, source, data_dir, comparison_dir)
    except Exception as exc:
        log.warning("Paper replay failed for %s (%s)", claim["strategy_id"], type(exc).__name__)
        proof = {"reason_code": "runtime"}
    with db() as conn:
        outcome = finish(conn, claim, inputs, proof, divergence_key, verify_tests)
    if outcome == "passed" and proof.get("comparison") and peer_replays:
        try:
            with db() as conn:
                conn.execute("BEGIN IMMEDIATE")
                current = dict(conn.execute("SELECT * FROM strategies WHERE id=?", (claim["strategy_id"],)).fetchone())
                replay = peer_replays.plan(conn, current)
                if proof["comparison"]["result_id"] == proof["result_id"] == replay["accepted_id"]:
                    peer_replays.publish(conn, replay["source"], proof["comparison"])
        except (ValueError, KeyError, TypeError, OSError, sqlite3.Error):
            log.warning("Comparison evidence unavailable for %s", claim["strategy_id"], exc_info=True)
    return True


def _extra_replay_headroom() -> bool:
    """Keep smaller or memory-constrained hosts on the serial path."""
    try:
        return (os.cpu_count() or 1) >= 8 and psutil.virtual_memory().available >= 4 * 1024**3
    except (OSError, psutil.Error):
        return False


def start_pass(
    db: _DB, data_dir: Path, divergence_key: _Key, verify_tests: _VerifyTests, register: Callable[[], None],
    *, replay_slot: Callable[[bool], AbstractContextManager[bool]], peer_replays: PeerReplay | None = None,
    scheduled: bool = False,
) -> None:
    """Scan once per scheduler tick and drain a bounded batch without blocking exits."""
    if not _PASS_LOCK.acquire(blocking=False):
        return

    pass_id = uuid4().hex

    def _work(deadline: float, extra: bool) -> None:
        try:
            for index in range(64):
                if time.monotonic() >= deadline or (extra and not _extra_replay_headroom()):
                    break
                with spare_slot(first_in_pass=index == 0, extra=extra) as available:
                    if not available:
                        break
                    with replay_slot(extra) as granted:
                        if not granted or not _process_one(
                            db, data_dir, divergence_key, verify_tests, register, pass_id, peer_replays, scheduled,
                        ):
                            break
        except Exception as exc:
            log.warning("Paper replay paused until the next scheduler tick (%s)", type(exc).__name__)

    def _drain() -> None:
        partner = None
        try:
            with db() as conn:
                if scheduled and read_system_mode(conn) == MODE_MANUAL:
                    return
                discover(conn)
                backlog = conn.execute(
                    "SELECT 1 " + _ACTIVE + " AND q.status='queued' LIMIT 1 OFFSET 1",
                    {"engine": BACKTEST_ENGINE_VERSION},
                ).fetchone()
            deadline = time.monotonic() + 480
            if backlog and _extra_replay_headroom():
                partner = threading.Thread(target=_work, args=(deadline, True), name="paper-revalidation-extra", daemon=True)
                try:
                    partner.start()
                except RuntimeError:
                    partner = None
            _work(deadline, False)
            # Repair only peers requested by an actual blocked paper gate.
            # Share the existing worker budget and yield to ordinary research.
            if peer_replays is None:
                return
            from forven.gauntlet.peer_replay import pending

            with db() as conn:
                peers = pending(conn)
            for sid in peers:
                if time.monotonic() >= deadline:
                    break
                with spare_slot(first_in_pass=False) as available, replay_slot(False) as granted:
                    if not available or not granted:
                        break
                    if scheduled:
                        with db() as conn:
                            if read_system_mode(conn) == MODE_MANUAL:
                                break
                    peer_replays.repair_one(db, data_dir, sid)
        except Exception as exc:
            log.warning("Paper replay discovery paused until the next scheduler tick (%s)", type(exc).__name__)
        finally:
            if partner is not None:
                partner.join()
            _PASS_LOCK.release()

    try:
        threading.Thread(target=_drain, name="paper-revalidation", daemon=True).start()
    except RuntimeError:
        _PASS_LOCK.release()
