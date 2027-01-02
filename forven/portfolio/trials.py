"""Register forward simulation criteria before seeing outcomes. No venue or live authority.

This log establishes what the local installation received and when. It does
not certify the origin, timestamps or completeness of an uploaded data set.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import Field, model_validator

from forven.portfolio.history import DAY, Replay, Standards
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import (
    ENGINE,
    Amount,
    Frozen,
    Millis,
    PolicySnapshot,
    Positive,
    encode,
    identity,
)
from forven.portfolio.pool_study import MAX_SCANS, Study
from forven.portfolio.profiles import Contract


class Basis(Frozen):
    equity_usd: Positive
    start_usd: Positive
    high_water_usd: Positive
    daily_floor_usd: Amount
    drawdown_floor_usd: Amount


class Plan(Frozen):
    mode: Literal["paper", "shadow", "replay"]
    standards: Standards
    policy: PolicySnapshot
    initial: Basis
    profiles: Annotated[tuple[Contract, ...], Field(min_length=1, max_length=500)]
    expected_scans: Annotated[tuple[Millis, ...], Field(min_length=1, max_length=MAX_SCANS)]
    pool: Study | None = None
    fee_bps: Annotated[Amount, Field(le=1000)]
    adverse_fee_bps: Annotated[Amount, Field(le=2000)]
    exit_slippage_bps: Annotated[Amount, Field(le=5000)]
    late_ms: Millis

    @model_validator(mode="after")
    def fixed(self) -> Plan:
        s = self.standards
        if self.pool:
            self.pool.validate_plan(self.profiles, s, self.initial.equity_usd)
        elif "pool" in (s.primary, s.benchmark):
            raise ValueError("pool_design_missing")
        if (
            self.policy.scope.network != "simulation"
            or self.policy.effective_ms > s.declared_ms
            or self.policy.expires_ms < s.end_ms
            or self.adverse_fee_bps <= self.fee_bps
            or s.benchmark_tolerance_ms is None
        ):
            raise ValueError("trial_bounds_invalid")
        if (
            self.expected_scans != tuple(sorted(set(self.expected_scans)))
            or self.expected_scans[0] < s.evaluation_ms
            or self.expected_scans[-1] >= s.end_ms
        ):
            raise ValueError("trial_schedule_invalid")
        if {at // DAY for at in self.expected_scans} != set(
            range(s.evaluation_ms // DAY, (s.end_ms - 1) // DAY + 1)
        ):
            raise ValueError("trial_days_missing")
        if (
            len({p.key for p in self.profiles}) != len(self.profiles)
            or any(p.known_ms > s.declared_ms for p in self.profiles)
            or sum(len(p.warmup) for p in self.profiles) > 50000
        ):
            raise ValueError("trial_profiles_invalid")
        return self

    @property
    def roster(self) -> tuple[str, ...]:
        return tuple(sorted({p.strategy_id for p in self.profiles}))

    @property
    def trial_id(self) -> str:
        return identity(ENGINE, "prospective", canonical(self))


def canonical(plan: Plan) -> str:
    data = plan.model_dump(mode="json")
    if not plan.pool:
        data.pop("pool", None)  # retain existing registered plan IDs
    data["profiles"].sort(key=lambda p: (p["strategy_id"], p["result_revision"]))
    return encode(data)


def protocol(tape: Replay) -> Plan:
    """Extract only the fixed assumptions, never signals, outcomes or future prices."""
    first = tape.frames[0].batch
    plan = Plan.model_validate(
        {
            "policy": first.policy,
            "initial": {
                key: getattr(first.snapshot, key) for key in Basis.model_fields
            },
            **{
                key: getattr(tape, key)
                for key in Plan.model_fields
                if key not in {"policy", "initial"}
            },
        }
    )
    roster = plan.roster
    if any(
        frame.batch.policy != plan.policy or frame.batch.expected != roster
        for frame in tape.frames
    ):
        raise ValueError("trial_universe_changed")
    return plan


@dataclass(frozen=True)
class Declaration:
    plan: Plan
    key: str
    manifest: str


def prepare(plan: Plan) -> Declaration:
    """Validate and normalize a possibly large warm-up history outside the writer lock."""
    plan = Plan.model_validate(plan)
    data = canonical(plan)
    if len(data) > 4_000_000:
        raise ValueError("trial_too_large")
    return Declaration(plan, identity(ENGINE, "prospective", data), data)


def register(conn: sqlite3.Connection, declaration: Declaration, at: int) -> dict:
    if not conn.in_transaction:
        raise ValueError("writer_required")
    plan, key, data = declaration.plan, declaration.key, declaration.manifest
    if plan.pool and declaration != prepare(plan):
        raise Conflict("trial_changed")
    s = plan.standards
    previous = conn.execute(
        "SELECT registered_ms,manifest FROM portfolio_trials WHERE trial_id=?", (key,)
    ).fetchone()
    if previous:
        if previous[1] != data:
            raise Conflict("trial_changed")
        at = previous[0]
    else:
        if not s.declared_ms <= at < s.evaluation_ms:
            raise ValueError("trial_registration_window")
        if plan.pool and conn.execute(
            """SELECT 1 FROM portfolio_trials WHERE scope=? AND start_ms<? AND end_ms>?
               AND json_type(manifest,'$.pool')='object' LIMIT 1""",
            (plan.policy.scope.key, s.end_ms, s.evaluation_ms),
        ).fetchone():
            # One primary policy per scope and window. Registered stresses
            # and the optional preference are evaluated in the same study.
            raise Conflict("pool_primary_already_registered")
        conn.execute(
            """INSERT INTO portfolio_trials(trial_id,scope,registered_ms,start_ms,end_ms,manifest,engine)
               VALUES (?,?,?,?,?,?,?)""",
            (key, plan.policy.scope.key, at, s.evaluation_ms, s.end_ms, data, ENGINE),
        )
    return {
        "trial_id": key,
        "registered_ms": at,
        "evaluation_ms": s.evaluation_ms,
        "end_ms": s.end_ms,
        "engine": ENGINE,
        "activation_allowed": False,
    }


def assignment(
    conn: sqlite3.Connection,
    tape: Replay,
    declaration: Declaration | None,
    run_id: str,
    at: int,
    *,
    recorded: bool = False,
) -> dict:
    """Seal before work begins. A failed or cancelled trial still consumes its input choice."""
    if not conn.in_transaction or tape.provenance != "prospective":
        raise ValueError("prospective_writer_required")
    if declaration and declaration.plan.pool:
        campaign = conn.execute(
            "SELECT 1 FROM pool_campaigns WHERE trial_id=?", (declaration.key,)
        ).fetchone()
        if bool(campaign) != recorded:
            raise Conflict("recording_input_required")
    saved = conn.execute(
        "SELECT result FROM portfolio_trial_inputs WHERE run_id=?", (run_id,)
    ).fetchone()
    if saved:
        return json.loads(saved[0])
    key = declaration.key if declaration else None
    plan = declaration.plan if declaration else None
    row = (
        conn.execute(
            "SELECT registered_ms,manifest,start_ms,end_ms,scope,engine FROM portfolio_trials WHERE trial_id=?",
            (key,),
        ).fetchone()
        if key
        else None
    )
    issue = None
    overlaps = None
    if row is None or plan is None or declaration is None:
        issue = "trial_not_registered" if plan else "trial_plan_incomplete"
    elif (
        row[1] != declaration.manifest
        or row[2] != plan.standards.evaluation_ms
        or row[3] != plan.standards.end_ms
        or row[4] != plan.policy.scope.key
        or row[5] != ENGINE
        or not plan.standards.declared_ms <= row[0] < row[2]
    ):
        raise Conflict("trial_changed")
    elif at < row[3]:
        issue = "trial_window_open"
    elif conn.execute(
        "SELECT 1 FROM portfolio_trial_inputs WHERE trial_id=? AND accepted=1", (key,)
    ).fetchone():
        issue = "trial_input_changed"
    else:
        overlaps = conn.execute(
            "SELECT count(*) FROM portfolio_trials WHERE scope=? AND start_ms<? AND end_ms>?",
            (row[4], row[3], row[2]),
        ).fetchone()[0]
        if overlaps > plan.standards.comparisons:
            issue = "trials_understated"
    result = {
        "trial_id": key if row else None,
        "registered_ms": row[0] if row else None,
        "received_ms": at,
        "overlapping_plans": overlaps,
        "reason": issue,
        "source_verified": False,
    }
    conn.execute(
        """INSERT INTO portfolio_trial_inputs(run_id,trial_id,accepted,result) VALUES(?,?,?,?)""",
        (run_id, result["trial_id"], int(issue is None), encode(result)),
    )
    return result


def recent(conn: sqlite3.Connection, limit: int) -> list[dict]:
    cursor = conn.execute(
        """SELECT t.trial_id,t.engine,t.registered_ms,t.start_ms AS evaluation_ms,t.end_ms,
                  json_extract(t.manifest,'$.standards.primary') AS candidate,
                  json_extract(t.manifest,'$.standards.benchmark') AS benchmark,
                  i.run_id AS input_id,r.run_id
           FROM portfolio_trials t
           LEFT JOIN portfolio_trial_inputs i ON t.trial_id=i.trial_id AND i.accepted=1
           LEFT JOIN portfolio_runs r ON r.run_id=i.run_id
           ORDER BY t.registered_ms DESC,t.trial_id LIMIT ?""",
        (limit,),
    )
    cursor.row_factory = sqlite3.Row
    return [dict(row) for row in cursor]
