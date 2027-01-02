"""Private forward recording for an isolated pool study.

There is deliberately no upload or API route for marking evidence verified.
Individual observations belong to a previously registered schedule. Only a
sealed local recording can be replayed as a witnessed simulation, and never
as permission to send or as proof about a production account.
"""

from __future__ import annotations

import json
import sqlite3
from bisect import bisect_left
from functools import lru_cache
from typing import Any

from pydantic import Field, StrictBool, StrictInt

from forven.portfolio import trials
from forven.portfolio.history import DAY, Frame, Replay
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import Frozen, Key, Millis, encode, identity
from forven.portfolio.ownership import atomic
from forven.portfolio.pool_study import CHUNK

# Each threshold must be attributable before the window starts.
REQUIRED = frozenset(
    {
        "primary",
        "benchmark",
        "comparisons",
        "min_daily_gain_usd",
        "operating_cost_usd_per_day",
        "block_days",
        "min_blocks",
        "min_regimes",
        "min_participation",
        "max_drawdown",
        "max_tail_loss_usd",
        "max_p95_latency_ms",
        "max_shortfall_bps",
        "min_families",
        "protection_ms",
        "fees",
        "late_ms",
        "policy",
        "balances",
        "universe",
    }
)


class Registration(Frozen):
    review: Key
    manifest: Key
    sources: dict[Key, Key]
    recorder: Key
    scope: Key
    # A late scan cannot be backfilled as a fresh prospective observation.
    capture_lag_ms: int = Field(strict=True, gt=0, le=60_000)


class Receipt(Frozen):
    trial_id: Key
    recorder: Key
    manifest: Key
    frame: Frame
    # Independent monitor's interval up to this scan. A gap is preserved.
    monitored_since_ms: Millis
    observed_ms: Millis
    continuous: StrictBool
    explained: StrictBool
    unauthorized: StrictInt = Field(ge=0)
    duplicates: StrictInt = Field(ge=0)
    missed_stops: StrictInt = Field(ge=0)
    unresolved: StrictInt = Field(ge=0)


@atomic
def start(
    conn: sqlite3.Connection, plan: trials.Plan, source: Registration, now: int
) -> str:
    """Register assumptions once. A later plan needs its own untouched window."""
    plan = trials.Plan.model_validate(plan)
    source = Registration.model_validate(source)
    study, s = plan.pool, plan.standards
    if (
        not study
        or source.scope != plan.policy.scope.key
        or source.manifest != study.source_manifest
        or set(source.sources) != REQUIRED
        or s.end_ms - s.evaluation_ms < 7 * DAY
        or s.end_ms - s.evaluation_ms < s.block_days * s.min_blocks * DAY
        or any(
            not p.position_rules
            or p.position_rules.max_holding_ms
            and p.position_rules.max_holding_ms > s.block_days * DAY
            for p in plan.profiles
        )
        or not s.declared_ms <= now < s.evaluation_ms
    ):
        raise Conflict("campaign_incomplete")
    trial = trials.prepare(plan)
    trials.register(conn, trial, now)
    changed = conn.execute(
        """INSERT INTO pool_campaigns VALUES(?,?,?,?,NULL,NULL)
                    ON CONFLICT DO NOTHING""",
        (trial.key, source.scope, encode(source), now),
    )
    if not changed.rowcount:
        row = conn.execute(
            "SELECT declaration,final_ms FROM pool_campaigns WHERE trial_id=?",
            (trial.key,),
        ).fetchone()
        if row[0] != encode(source) or row[1] is not None:
            raise Conflict("recorder_changed")
    return trial.key


@lru_cache(maxsize=2)
def _plan(key: str, manifest: str) -> trials.Plan:
    """Validate the exact stored bytes once, including a possible 64,000-scan calendar."""
    plan = trials.Plan.model_validate_json(manifest)
    if plan.trial_id != key:
        raise Conflict("recorder_changed")
    return plan


def _read(
    conn: sqlite3.Connection, key: str
) -> tuple[trials.Plan, Registration, dict[str, Any] | None]:
    row = conn.execute(
        """SELECT t.manifest,c.declaration,c.result,c.scope,c.opened_ms,t.registered_ms
                       FROM pool_campaigns c JOIN portfolio_trials t USING(trial_id)
                       WHERE c.trial_id=?""",
        (key,),
    ).fetchone()
    if not row:
        raise Conflict("recorder_missing")
    p = _plan(key, row[0])
    source = Registration.model_validate_json(row[1])
    if (
        not p.pool
        or p.pool.source_manifest != source.manifest
        or source.scope != row[3]
        or p.policy.scope.key != row[3]
        or set(source.sources) != REQUIRED
        or not p.standards.declared_ms <= row[5] <= row[4] < p.standards.evaluation_ms
    ):
        raise Conflict("recorder_changed")
    return p, source, json.loads(row[2]) if row[2] else None


def _verify(plan: trials.Plan, source: Registration, item: Receipt, now: int) -> None:
    f = item.frame
    b = f.batch
    at = b.snapshot.as_of_ms
    latest = max(
        [
            at,
            *(
                q.received_ms
                for a in f.entries
                for q in (a.quote, a.markout, a.horizon)
                if q
            ),
            *(
                fact.protected_ms
                for fact in f.pool_signals
                if fact.protected_ms is not None
            ),
        ]
    )
    idx = bisect_left(plan.expected_scans, at)
    if (
        item.recorder != source.recorder
        or item.manifest != source.manifest
        or not item.monitored_since_ms
        <= at
        <= latest
        <= item.observed_ms
        <= now
        <= at + source.capture_lag_ms
        or latest >= plan.standards.end_ms
        or idx == len(plan.expected_scans)
        or plan.expected_scans[idx] != at
        or b.policy != plan.policy
        or b.expected != plan.roster
        or b.mode != plan.mode
        or f.reconstructed
        or not f.funding_complete
        or any(i.source != "scanner" for i in b.intents)
        or any(fact.available_ms > at for fact in f.pool_signals)
        or (
            at == plan.expected_scans[0]
            and any(
                getattr(b.snapshot, k) != getattr(plan.initial, k)
                for k in trials.Basis.model_fields
            )
        )
    ):
        raise Conflict("invalid_prospective_frame")


@atomic
def record(conn: sqlite3.Connection, item: Receipt, now: int) -> bool:
    item = Receipt.model_validate(item)
    key = item.trial_id
    at = item.frame.batch.snapshot.as_of_ms
    plan, source, prior = _read(conn, key)
    existing = conn.execute(
        "SELECT digest,payload FROM pool_frames WHERE trial_id=? AND at_ms=?", (key, at)
    ).fetchone()
    if existing:
        if existing[0] != identity(item) or existing[1] != encode(item):
            raise Conflict("prospective_receipt_changed")
        return False
    if prior:
        raise Conflict("campaign_sealed")
    _verify(plan, source, item, now)
    last = conn.execute(
        "SELECT at_ms,captured_ms FROM pool_frames WHERE trial_id=? ORDER BY at_ms DESC LIMIT 1",
        (key,),
    ).fetchone()
    if last and (last[0] >= at or last[1] > now):
        raise Conflict("prospective_clock_regression")
    conn.execute(
        "INSERT INTO pool_frames VALUES(?,?,?,?,?)",
        (key, at, now, identity(item), encode(item)),
    )
    return True


def _scan(
    conn: sqlite3.Connection, key: str, plan: trials.Plan, source: Registration
) -> tuple[list[Frame], dict[str, Any]]:
    rows = conn.execute(
        """SELECT at_ms,captured_ms,digest,payload FROM pool_frames
                       WHERE trial_id=? ORDER BY at_ms""",
        (key,),
    )
    frames = []
    seen = set()
    blockers = set()
    digest = identity(key, source)
    end = plan.standards.evaluation_ms
    duration = 0
    missing = set(plan.expected_scans)
    while chunk := rows.fetchmany(CHUNK):
        for at, captured, check, raw in chunk:
            item = Receipt.model_validate_json(raw)
            if (
                item.trial_id != key
                or item.frame.batch.snapshot.as_of_ms != at
                or check != identity(item)
            ):
                raise Conflict("prospective_record_corrupt")
            _verify(plan, source, item, captured)
            digest = identity(digest, captured, check)
            missing.discard(at)
            frames.append(item.frame)
            if (
                not item.continuous
                or item.frame.watcher_down
                or item.monitored_since_ms > end
            ):
                blockers.add("monitoring_gap")
            if item.continuous and not item.frame.watcher_down:
                duration += max(0, at - max(end, item.monitored_since_ms))
            end = at
            if not item.explained:
                blockers.add("unexplained_difference")
            for name in ("duplicates", "unauthorized", "missed_stops", "unresolved"):
                if getattr(item, name):
                    blockers.add(name)
            for i in item.frame.batch.intents:
                if (
                    not i.gate
                    and i.source == "scanner"
                    and i.known_ms <= at < i.expires_ms
                ):
                    seen.add(
                        identity(
                            i.strategy_id,
                            i.result_revision,
                            i.asset,
                            i.side,
                            i.bar_ms,
                            i.timeframe,
                            i.ordinal,
                        )
                    )
    if missing:
        blockers.add("scan_coverage")
    if duration < 7 * DAY:
        blockers.add("monitoring_short")
    if len(seen) < 25:
        blockers.add("insufficient_signals")
    return frames, {
        "digest": digest,
        "monitored_ms": duration,
        "distinct_signals": len(seen),
        "expected": len(plan.expected_scans),
        "recorded": len(frames),
        "missing": sorted(missing),
        "holds": sorted(blockers),
    }


def finish(conn: sqlite3.Connection, key: str, now: int) -> dict[str, Any]:
    """Seal before analysis. Never hold a SQLite writer during replay or bootstrapping."""
    from forven.portfolio.replay import simulate

    if conn.in_transaction:
        raise Conflict("commit_forward_frames_first")
    with conn:
        conn.execute("BEGIN")
        plan, source, prior = _read(conn, key)
        if now < plan.standards.end_ms:
            raise Conflict("campaign_open")
        frames, coverage = _scan(conn, key, plan, source)
        if prior:
            if prior["coverage"] != coverage:
                raise Conflict("prospective_record_corrupt")
            if prior["status"] != "sealed":
                return prior
    result = {
        "trial_id": key,
        "network": "simulation",
        "activation_allowed": False,
        "coverage": coverage,
        "comparison": None,
        "status": "incomplete",
    }
    tape = None
    if frames and not coverage["missing"]:
        tape = Replay.model_validate(
            {
                **plan.model_dump(exclude={"initial", "policy"}),
                "provenance": "prospective",
                "frames": frames,
            }
        )
        if trials.protocol(tape) != plan:
            raise Conflict("trial_changed")
    if tape:
        result["status"] = "sealed"
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        current = _read(conn, key)[2]
        if current and current != prior:
            raise Conflict("campaign_sealed")
        if conn.execute(
            "SELECT COUNT(*) FROM pool_frames WHERE trial_id=?", (key,)
        ).fetchone()[0] != len(frames):
            raise Conflict("campaign_advanced")
        if tape:
            registration = trials.assignment(
                conn, tape, trials.prepare(plan), tape.run_id, now, recorded=True
            )
            if not registration["reason"] and not coverage["holds"]:
                registration = {
                    **registration,
                    "source_verified": True,
                    "source_kind": "recording",
                    "source_digest": coverage["digest"],
                }
        if not prior:
            # Commit a durable seal even if scoring later fails or is interrupted.
            conn.execute(
                "UPDATE pool_campaigns SET final_ms=?,result=? WHERE trial_id=?",
                (now, encode(result), key),
            )
    if tape:
        comparison = simulate(tape, registration=registration).summary["comparison"]
        sealed = encode(result)
        result = {
            **result,
            "comparison": comparison,
            "status": "review_only"
            if not coverage["holds"] and not comparison["reasons"]
            else "inconclusive",
        }
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if not conn.execute(
                "UPDATE pool_campaigns SET result=? WHERE trial_id=? AND result=?",
                (encode(result), key, sealed),
            ).rowcount:
                raise Conflict("campaign_sealed")
    return result
