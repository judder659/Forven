"""Versioned research authority for isolated paper profiles.

This module never dispatches work. A research preference cannot broaden the
system mode or grant permission to change settings, make a trade or publish.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
from typing import Annotated, Literal, Self

from pydantic import Field, field_validator, model_validator

from forven.research_missions import authority_schema
from forven.research_missions import ledger, policy, repository as repo
from forven.research_missions.models import Blocked, MissionError, Request
from forven.system_pause import MODE_AUTO, MODE_MANUAL, VALID_MODES
from forven.work_budget import check_work_budget

install_schema = authority_schema.install_grants

Scope = Literal["paper_gap", "queue_replay", "synthetic", "research", "btc_overlap", "btc_range_gap"]
Mode = Literal["directed", "assisted", "autonomous", "stopped"]
Amount = Annotated[int, Field(ge=0, le=1_000_000_000)]
Tokens = Annotated[int, Field(ge=0, le=100_000_000)]
Model = Annotated[str, Field(pattern=r"^[a-z0-9-]{1,40}:[A-Za-z0-9_./:-]{1,160}$")]
_ACTIVE = ("assisted", "autonomous")
_INVALID = "The saved research policy could not be verified."
_OFF = "Research coordination requires the separately enabled, disarmed paper rehearsal."


def _utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("An explicit time zone is required.")
    return parsed.astimezone(timezone.utc)


def _stamp(value: datetime) -> str:
    return value.isoformat(timespec="microseconds")


class Grant(Request):
    """Only the listed local exercises exist. Routes are for recording fakes only."""

    expires_at: str = Field(min_length=16, max_length=40)
    scopes: list[Scope] = Field(min_length=1, max_length=6)
    max_experiments: int = Field(ge=1, le=100)
    concurrency: int = Field(ge=1, le=4)
    daily_tokens: Tokens = 0
    weekly_tokens: Tokens = 0
    daily_microusd: Amount = 0
    weekly_microusd: Amount = 0
    planning_daily_microusd: Amount = 0
    allowed_models: list[Model] = Field(default_factory=list, max_length=16)
    destinations: list[Literal["local", "remote"]] = Field(default_factory=lambda: ["local"], min_length=1, max_length=2)

    @field_validator("expires_at")
    @classmethod
    def _expiry(cls, value: str) -> str:
        try:
            return _stamp(_utc(value))
        except (ValueError, OverflowError) as exc:
            raise ValueError("Use an expiry with an explicit time zone.") from exc

    @model_validator(mode="after")
    def _limits(self) -> Self:
        if {"btc_overlap", "btc_range_gap"}.intersection(self.scopes) and (
            "paper_gap" not in self.scopes or self.max_experiments < 2 or self.daily_tokens < ledger.FIXTURE_TOKENS
        ):
            raise ValueError("A local BTC study requires a paper follow-up, two experiments and 16 daily tokens.")
        for items in (self.scopes, self.allowed_models, self.destinations):
            if len(set(items)) != len(items):
                raise ValueError("Only list each permission once.")
        if (not self.planning_daily_microusd <= self.daily_microusd <= self.weekly_microusd
                or self.daily_tokens > self.weekly_tokens):
            raise ValueError("Keep planning within daily limits and daily limits within weekly limits.")
        return self


class Change(Request):
    expected_version: int = Field(ge=0, le=2_147_483_647)
    mode: Mode
    grant: Grant | None = None

    @model_validator(mode="after")
    def _grant(self) -> Self:
        if (self.mode in _ACTIVE) != (self.grant is not None):
            raise ValueError("Provide a grant only for Assisted or Autonomous research.")
        return self


def enabled() -> bool:
    """Require the B1 opt-ins and a separate, already initialized paper profile."""
    return os.getenv("FORVEN_RESEARCH_PHASE4") == "1" and policy.shadow_enabled() and policy.isolated_profile()


def _system(conn: sqlite3.Connection) -> tuple[str, str | None, str]:
    """Require affirmative, current Full Auto. Never infer it from absent legacy flags."""
    row = conn.execute("""
        SELECT CASE WHEN length(CAST(value AS BLOB))<=65536 THEN value END,updated_at
        FROM kv WHERE key='system_state'
    """).fetchone()
    if row is None:
        return MODE_MANUAL, "Full Auto is required for background research.", repo.digest(None)
    try:
        state = json.loads(row[0])
        mode = state["system_mode"]
        if mode not in VALID_MODES or type(state["paused"]) is not bool or type(state["generation_paused"]) is not bool:
            raise ValueError
        # Persist the revision as well as the flags. Restoring Full Auto
        # after a pause must not reactivate the previous permission.
        revision = repo.digest([state, row[1]])
        # Changing from the foreground rehearsal to normal services (or
        # copying a runtime profile) must never activate an existing grant.
        if os.getenv("FORVEN_RESEARCH_RUNTIME") == "1":
            revision = "runtime:" + repo.digest([str(Path(os.environ["FORVEN_HOME"]).resolve()), revision])
    except (TypeError, KeyError, ValueError, RuntimeError, OSError):
        return "unknown", "The system mode could not be verified.", repo.digest("unknown")
    reason = None
    if state["paused"]:
        reason = "The system is paused."
    elif mode != MODE_AUTO:
        reason = "Full Auto is required for background research."
    elif state["generation_paused"]:
        reason = "Generation is paused."
    return mode, reason, revision


def _legacy(conn: sqlite3.Connection) -> dict:
    from forven.research_missions import creation_owner

    current = creation_owner.status(conn)
    return {"owner": current["owner"], "enabled": current["enabled"]}


def _snapshot(conn: sqlite3.Connection) -> dict:
    row = conn.execute("SELECT * FROM research_policy_versions ORDER BY version DESC LIMIT 1").fetchone()
    if row is None:
        return {"version": 0, "mode": "directed", "grant_id": None, "grant": None, "starts_at": None,
                "revoked_grant_id": None,
                "revoked_at": None, "digest": repo.digest([0, "directed"]), "system_digest": None}
    record = dict(row)
    digest = record.pop("digest")
    try:
        if digest != repo.digest(record):
            raise ValueError
        grant = record.pop("grant_json")
        parsed = Change(expected_version=record["version"] - 1, mode=record["mode"],
                        grant=json.loads(grant) if grant is not None else None)
        record["grant"] = parsed.grant.model_dump() if parsed.grant else None
        record["digest"] = digest
        return record
    except (ValueError, TypeError, OverflowError, RecursionError) as exc:
        raise MissionError(_INVALID, 503) from exc


def status(conn: sqlite3.Connection) -> dict:
    """A read-only projection. Seeing an active grant is never sufficient for admission."""
    if not enabled():
        raise MissionError(_OFF, 503)
    result = _snapshot(conn)
    saved_revision = result.pop("system_digest")
    system_mode, system_reason, revision = _system(conn)
    mode = result["mode"]
    coordinator = "runtime" if os.getenv("FORVEN_RESEARCH_RUNTIME") == "1" else "foreground"
    grant_coordinator = "runtime" if (saved_revision or "").startswith("runtime:") else "foreground"
    matches = mode not in _ACTIVE or grant_coordinator == coordinator
    reason = None
    if mode == "stopped":
        reason = "The operator stopped coordinated research."
    elif mode in _ACTIVE:
        now = _utc(policy.now())
        if not matches:
            reason = "The research coordinator changed. Stop the earlier work and issue a new grant."
        elif now >= _utc(result["grant"]["expires_at"]):
            reason = "The research grant expired."
        elif now < _utc(result["starts_at"]):
            reason = "The research grant has not started."
        elif system_reason:
            reason = system_reason
        elif saved_revision != revision:
            reason = "System controls changed. Review the scope and issue a new grant."
    used = conn.execute("SELECT COUNT(*) FROM research_grant_usage WHERE version=?", (result["version"],)).fetchone()[0]
    active = conn.execute("SELECT COUNT(*) FROM research_grant_usage WHERE released_at IS NULL").fetchone()[0]
    return {**result, "effective_mode": "stopped" if reason else mode, "reason": reason,
            "coordinator": coordinator, "coordinator_matches": matches,
            "system_mode": system_mode, "system_hold": system_reason, "legacy": _legacy(conn),
            "used_experiments": used, "active_experiments": active}


def _writer(conn: sqlite3.Connection) -> None:
    if not conn.in_transaction:
        raise RuntimeError("Research authority writes require the caller's immediate transaction.")


def change(conn: sqlite3.Connection, request: Change) -> dict:
    """Supersede exactly one revision, including a grant that has already expired."""
    _writer(conn)
    if not enabled():
        raise MissionError(_OFF, 503)
    prior = _snapshot(conn)
    if request.expected_version != prior["version"]:
        raise MissionError("The research policy changed. Refresh before deciding.")
    now = _utc(policy.now())
    if request.grant and not timedelta(0) < _utc(request.grant.expires_at) - now <= timedelta(days=30):
        raise MissionError("Choose a future grant expiry within 30 days.", 422)
    _, _, revision = _system(conn)
    record = {
        "version": prior["version"] + 1, "mode": request.mode, "starts_at": _stamp(now),
        "grant_id": repo.new_id() if request.grant else None,
        "grant_json": repo.encode(request.grant.model_dump()) if request.grant else None,
        "system_digest": revision, "revoked_grant_id": prior["grant_id"],
        "revoked_at": _stamp(now) if prior["grant_id"] else None,
    }
    conn.execute("""
        INSERT INTO research_policy_versions(version,mode,starts_at,grant_id,grant_json,
                                             system_digest,revoked_grant_id,revoked_at,digest)
        VALUES(:version,:mode,:starts_at,:grant_id,:grant_json,:system_digest,:revoked_grant_id,:revoked_at,:digest)
    """, {**record, "digest": repo.digest(record)})
    return status(conn)


def require(
    conn: sqlite3.Connection, version: int, *, mode: str, scope: str | None = None, source_at: str | None = None,
) -> dict:
    """Fence each effect to its exact active grant in the caller's snapshot."""
    current = status(conn)
    if type(version) is not int or current["version"] != version or current["mode"] != mode:
        raise MissionError("The research policy changed. Refresh before deciding.")
    if current["reason"] or mode not in _ACTIVE:
        raise MissionError(current["reason"] or "An active research grant is required.")
    if scope is not None and scope not in current["grant"]["scopes"]:
        raise MissionError("The research grant does not include this scope.")
    if source_at is not None:
        try:
            if not _utc(current["starts_at"]) <= _utc(source_at) <= _utc(policy.now()):
                raise ValueError
        except (ValueError, TypeError, OverflowError) as exc:
            raise MissionError("The source event is outside the grant period.") from exc
    return current


def usage(conn: sqlite3.Connection, *, since: str | None = None) -> dict[str, int]:
    """Mission ceilings only. Planning totals are owned by the routing ledger."""
    tokens = conn.execute("""
        SELECT COALESCE(SUM(tokens),0) FROM research_grant_usage
        WHERE ? IS NULL OR released_at IS NULL OR released_at>=? OR reserved_at>=?
    """, (since, since, since)).fetchone()[0]
    return {"tokens": tokens, "microusd": 0}


def check_delegated_receipts(conn: sqlite3.Connection) -> None:
    """Check every delegated comparison, including older grants and late charges.

    Each assignment has one task and at most one declaration call. Join by the
    indexed task IDs independently so losing either journal cannot hide a call.
    Read only headers, even for a large study. Stop at the first disagreement.
    """
    from forven.research_missions import budgets

    rows = conn.execute("""
        SELECT x.mission_id,x.id,x.scope_digest,x.plan_digest,x.consumed_at,x.report_json IS NOT NULL AS reported,
               a.task_id,r.id AS reservation,r.state,c.id AS profile,c.state AS profile_state,m.id AS charge,
               json_extract(e.payload_json,'$.receipt_id') AS recorded
        FROM research_mandates d JOIN research_decisions s ON s.id=d.decision_id
        LEFT JOIN research_experiments x ON x.mission_id=d.mission_id
        LEFT JOIN research_attempts a ON a.mission_id=x.mission_id AND a.experiment_id=x.id
        LEFT JOIN research_reservations r ON r.mission_id=d.mission_id AND r.task_id=a.task_id
        LEFT JOIN agent_call_reservations c ON c.task_id=a.task_id
        LEFT JOIN agent_model_calls m ON m.task_id=a.task_id
        LEFT JOIN research_events e ON e.mission_id=d.mission_id AND e.action='usage_reserved'
        WHERE s.scope IN ('synthetic','queue_replay','btc_overlap','btc_range_gap')
    """)
    error = "Reconcile the delegated comparison and profile receipts before starting new work."
    for row in rows:
        check_work_budget()
        settled = row["state"] == "settled"
        # An unsent reservation is already counted in the grant and must
        # remain usable at the final dispatch fence. No charge exists yet.
        expected = "pending" if row["state"] == "reserved" else row["state"]
        if (not row["task_id"] or row["recorded"] != row["reservation"] or row["profile"] != row["reservation"]
                or row["profile_state"] != expected or row["charge"] != (row["reservation"] if settled else None)):
            raise MissionError(error)
        try:
            ledger.check_receipts(conn, row["mission_id"])
            if settled or row["consumed_at"] or row["reported"]:
                budgets.require_verified(conn, row)
        except (Blocked, ValueError, KeyError, TypeError, OverflowError, RecursionError) as exc:
            raise MissionError(error) from exc


def _check_limits(conn: sqlite3.Connection, now: datetime, grant: dict, tokens: int) -> dict[str, int]:
    from forven.research_missions import research_routes

    research_routes.check_ledger(conn)
    totals = research_routes.usage(conn)
    if totals["unresolved"] or totals["overruns"] or conn.execute("""
        SELECT 1 FROM research_reservations WHERE state IN ('held','conflict','overrun','dispatched')
        UNION ALL SELECT 1 FROM agent_call_reservations WHERE state IN ('held','unverified','overrun')
        LIMIT 1
    """).fetchone():
        raise MissionError("Reconcile outstanding research usage before starting new work.")
    remaining = {}
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    for period, start in (("daily", midnight), ("weekly", midnight - timedelta(days=now.weekday()))):
        since = _stamp(start)
        ceilings = usage(conn, since=since)
        planning = research_routes.usage(conn, since=since)
        for unit, extra in (("tokens", tokens), ("microusd", 0)):
            total = ceilings[unit] + planning[f"reserved_{unit}"] + planning[f"settled_{unit}"]
            key = f"{period}_{unit}"
            remaining[key] = grant[key] - total
            if extra > remaining[key]:
                raise MissionError(f"The {period} research allowance cannot cover this comparison.")
    return remaining


def allowance(conn: sqlite3.Connection, current: dict, now: str) -> dict | None:
    """Same ceilings as admission. This projection never reserves a slot."""
    if current["effective_mode"] not in _ACTIVE:
        return None
    midnight = _utc(now).replace(hour=0, minute=0, second=0, microsecond=0)
    monday = midnight - timedelta(days=midnight.weekday())
    committed = {
        "daily_tokens": usage(conn, since=_stamp(midnight))["tokens"],
        "weekly_tokens": usage(conn, since=_stamp(monday))["tokens"],
        "daily_reset_at": _stamp(midnight + timedelta(days=1)),
        "weekly_reset_at": _stamp(monday + timedelta(days=7)),
    }
    try:
        amounts = _check_limits(conn, _utc(now), current["grant"], 0)
    except MissionError as exc:
        return {"remaining": None, "hold": str(exc), "committed": committed}
    return {"remaining": amounts, "hold": None, "committed": committed}


def _reserved_follow_up(conn: sqlite3.Connection, version: int, now: datetime, parent: str | None) -> int:
    """Protect a matching offer and its one possible child until expiry or disposition."""
    rows = conn.execute("""
        SELECT d.scope,d.source_id,e.state,d.expires_at FROM research_decisions d
        JOIN research_decision_events e ON e.decision_id=d.id
        LEFT JOIN research_mandates x ON x.decision_id=d.id
        WHERE d.policy_version=? AND e.version=(
            SELECT MAX(version) FROM research_decision_events WHERE decision_id=d.id)
        AND (d.scope IN ('btc_overlap','btc_range_gap') OR
             (d.scope='paper_gap' AND json_extract(d.content_json,'$.follow_up_scope') IS NOT NULL
              AND (e.state='dispatched' OR (e.state='pending' AND d.expires_at>?)
                   OR (e.state='completed' AND EXISTS (
                       SELECT 1 FROM research_proposal_outcomes f
                       JOIN research_portfolio_observations o ON o.id=f.observation_id
                       WHERE f.mission_id=x.mission_id AND f.outcome='persisted' AND o.window_end>?)))))
    """, (version, _stamp(now), _stamp(now - timedelta(days=2))))
    reserved = 0
    for scope, source, state, expiry in rows:
        if scope != "paper_gap":
            # All paths share one local attempt, even after rejection.
            return int(state == "pending" and expiry > _stamp(now))
        reserved = max(reserved, 2 if state == "pending" and source != parent else 1)
    return reserved


def check_capacity(
    conn: sqlite3.Connection, current: dict, scope: str, now: datetime, *, source_id: str | None = None,
) -> int:
    """The offer and the atomic debit must agree on known costs and availability."""
    grant = current["grant"]
    if current["active_experiments"] >= grant["concurrency"]:
        raise MissionError("All granted research slots are occupied.")
    if current["used_experiments"] >= grant["max_experiments"]:
        raise MissionError("The research grant has no experiments remaining.")
    local = {"btc_overlap", "btc_range_gap"}
    remaining = grant["max_experiments"] - current["used_experiments"]
    if remaining <= 2 and scope not in local and local.intersection(grant["scopes"]):
        parent = source_id if scope == "paper_gap" else None
        if remaining <= _reserved_follow_up(conn, current["version"], now, parent):
            raise MissionError("The remaining experiments are reserved for the requested BTC study.")
    tokens = ledger.FIXTURE_TOKENS if scope in ("synthetic", "queue_replay", "btc_overlap", "btc_range_gap") else 0
    _check_limits(conn, now, grant, tokens)
    return tokens


def reserve(
    conn: sqlite3.Connection, version: int, *, mode: str, scope: str, decision_id: str, source_at: str,
) -> bool:
    """Claim one experiment once. Prior grants keep active slots until reconciled."""
    _writer(conn)
    if not source_at or not decision_id or not scope:
        raise MissionError("A research experiment requires its original decision and source.")
    current = require(conn, version, mode=mode, scope=scope, source_at=source_at)
    previous = conn.execute("""
        SELECT version,scope,source_at,released_at FROM research_grant_usage WHERE decision_id=?
    """, (decision_id,)).fetchone()
    source = _stamp(_utc(source_at))
    if previous:
        if tuple(previous) == (version, scope, source, None):
            return False
        raise MissionError("This decision already used its research allowance.")
    now = _utc(policy.now())
    tokens = check_capacity(conn, current, scope, now)
    conn.execute("""
        INSERT INTO research_grant_usage(decision_id,version,scope,source_at,reserved_at,tokens)
        VALUES(?,?,?,?,?,?)
    """, (decision_id, version, scope, source, _stamp(now), tokens))
    return True


def release(conn: sqlite3.Connection, decision_id: str) -> bool:
    """Drain concurrency even after stop or rollback. The experiment remains consumed."""
    _writer(conn)
    return conn.execute("""
        UPDATE research_grant_usage SET released_at=? WHERE decision_id=? AND released_at IS NULL
    """, (_stamp(_utc(policy.now())), decision_id)).rowcount == 1
