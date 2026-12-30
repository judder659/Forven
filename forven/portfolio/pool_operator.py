"""Operator-facing read models and versioned simulation policies.

The policy namespace is disjoint from live configuration, strategy state, the
pool owner and operator authorization. No exchange clients are imported here.
"""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Annotated, Literal

from pydantic import Field, StrictInt

from forven.portfolio import (
    book,
    evidence,
    ownership,
    pool_observation,
    pool_signals,
    read_model,
)
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import Frozen, Key, Millis, encode, identity
from forven.portfolio.pool_commands import revision
from forven.portfolio.pool_models import Limits
from forven.portfolio.pool_paper import PaperPolicy
from forven.portfolio.pool_preview import PreviewRequest, render
from forven.portfolio.sizing import ZERO, decimal, fmt


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def _scope(conn: sqlite3.Connection, requested: str | None) -> str:
    actual = identity(book.account_scope(book.kv(conn, "daemon_state")))
    if requested is not None and actual != requested:
        raise Conflict("account_changed")
    return actual


def _lab(scope: str) -> str:
    return identity("pool-sandbox-only-v1", scope)


def _settings(conn: sqlite3.Connection, scope: str) -> tuple[PaperPolicy, Limits, int]:
    lab = _lab(scope)
    row = conn.execute(
        """SELECT receipt FROM pool_commands WHERE scope=? AND action IN ('publish','rollback')
                      ORDER BY version DESC LIMIT 1""",
        (lab,),
    ).fetchone()
    if row:
        data = json.loads(row[0])
        return (
            PaperPolicy.model_validate(data["policy"]),
            Limits.model_validate(data["limits"]),
            revision(conn, lab),
        )
    return PaperPolicy.preset(), Limits(revision="sandbox-r8"), revision(conn, lab)


def preview(body: PreviewRequest) -> dict:
    with read_model.read() as conn:
        scope = _scope(conn, body.scope_id)
        active, limits, version = _settings(conn, scope)
    return render(body, active, limits, version, now_ms())


class Change(Frozen):
    request_id: Key
    expected_revision: Annotated[StrictInt, Field(ge=0)]
    preview_digest: Key
    preview_ms: Millis
    draft: PreviewRequest
    action: Literal["publish", "rollback", "normal_example"]
    confirm: Literal["SIMULATION_ONLY"]


def change(body: Change) -> dict:
    """Recompute first. Compare version and scope under lock. One receipt per operator request."""
    from forven.db import get_db_immediate

    scope = body.draft.scope_id
    with read_model.read() as reader:
        _scope(reader, scope)
        prior_policy, prior_limits, prior_version = _settings(reader, scope)
    confirmed = render(
        body.draft, prior_policy, prior_limits, prior_version, body.preview_ms
    )
    lab = _lab(scope)
    digest = identity(body, "authenticated_operator")
    with get_db_immediate(timeout_seconds=1) as conn:
        _scope(conn, scope)
        row = conn.execute(
            "SELECT digest,receipt FROM pool_commands WHERE scope=? AND request_id=?",
            (lab, body.request_id),
        ).fetchone()
        if row:
            if row[0] != digest:
                raise Conflict("idempotency_conflict")
            return json.loads(row[1])
        now = now_ms()
        policy, limits, version = _settings(conn, scope)
        if (
            version != body.expected_revision
            or prior_version != version
            or policy != prior_policy
            or limits != prior_limits
        ):
            raise Conflict("stale_revision")
        if (
            confirmed["digest"] != body.preview_digest
            or not body.preview_ms <= now < confirmed["expires_ms"]
        ):
            raise Conflict("stale_preview")
        normal = None
        if body.action == "normal_example":
            if (
                not confirmed["after"]["exception_possible"]
                or body.draft.limits
                or body.draft.policy
            ):
                raise Conflict("normal_example_unavailable")
            normal = confirmed["after"]["decision"]["fit"]["normal"]
            policy_json, limits_json = (
                policy.model_dump(mode="json"),
                limits.model_dump(mode="json"),
            )
        else:
            policy_json, limits_json = confirmed["policy"], confirmed["limits"]
            if body.action == "rollback":
                old = conn.execute(
                    """SELECT receipt FROM pool_commands WHERE scope=? AND action IN
                    ('publish','rollback') ORDER BY version DESC LIMIT 1 OFFSET 1""",
                    (lab,),
                ).fetchone()
                historical = (
                    json.loads(old[0])
                    if old
                    else {
                        "policy": PaperPolicy.preset().model_dump(mode="json"),
                        "limits": Limits(revision="sandbox-r8").model_dump(mode="json"),
                    }
                )
                can_rollback = conn.execute(
                    """SELECT 1 FROM pool_commands WHERE scope=? AND
                                           action IN ('publish','rollback') LIMIT 1""",
                    (lab,),
                ).fetchone()
                if (
                    not can_rollback
                    or policy_json != historical["policy"]
                    or limits_json != historical["limits"]
                ):
                    raise Conflict("rollback_target_changed")
        receipt = {
            "version": version + 1,
            "scope_id": scope,
            "actor": "authenticated_operator",
            "action": body.action,
            "request_id": body.request_id,
            "at_ms": now,
            "preview_digest": body.preview_digest,
            "policy": policy_json,
            "limits": limits_json,
            "network": "simulation",
            "activation_allowed": False,
            "normal_example": normal,
            "scenario": confirmed["scenario"],
        }
        conn.execute(
            "INSERT INTO pool_commands VALUES(?,?,?,?,?,?,?)",
            (
                lab,
                body.request_id,
                version + 1,
                now,
                body.action,
                digest,
                encode(receipt),
            ),
        )
        return receipt


def _evidence(conn: sqlite3.Connection, now: int) -> dict:
    from forven.probation import READY_FORMAT, READY_KV_KEY, READY_MAX_AGE_SECONDS

    payload = book.kv(conn, READY_KV_KEY)
    when = book.timestamp(payload.get("checked_at"))
    current = bool(
        when
        and 0 <= now - when <= READY_MAX_AGE_SECONDS * 1000
        and not payload.get("volume_pending")
        and payload.get("format") == READY_FORMAT
    )
    from forven.portfolio.pool_eligibility import progress

    entries = payload.get("strategies") or []
    tracked = progress(conn, _scope(conn, None), entries, now)
    reports = []
    for e in entries:
        if not isinstance(e, dict) or not e.get("strategy_id"):
            continue
        evidence_data = e.get("evidence") or {}
        checks = e.get("failing") or []
        reports.append(
            {
                "strategy": e["strategy_id"],
                "name": e.get("display_id") or e["strategy_id"],
                "asset": e.get("home_coin") or e.get("symbol"),
                "first": evidence_data.get("first", "unclassified"),
                "action": evidence_data.get("action", "await_watchdog"),
                "robustness": evidence_data.get("robustness"),
                "matched": (e.get("confirmation") or {}).get("matched"),
                "need": e.get("need_trades"),
                "pace": e.get("accepted_pace"),
                "observed_ms": None,
                **tracked.get(e["strategy_id"], {}),
                "holds": [
                    c.get("code") or c.get("key", "unknown")
                    for c in checks
                    if isinstance(c, dict)
                ],
                "checked_ms": book.timestamp(e.get("checked_at")) or when,
            }
        )
    return {
        **evidence.audit([e for e in entries if isinstance(e, dict)]),
        "current": current,
        "checked_ms": when,
        "rows": reports,
    }


def signals(
    scope_id: str,
    to_ms: int,
    version: str,
    group: pool_signals.Category | None,
    search: str,
    offset: int,
    limit: int,
) -> dict:
    with read_model.read() as conn:
        scope = _scope(conn, scope_id)
        if to_ms > now_ms() or not 1 <= limit <= 100 or offset < 0 or len(search) > 80:
            raise ValueError("invalid_signal_window")
        return pool_signals.page(
            conn, scope, to_ms, version, group, search, offset, limit
        )


def snapshot(scope_id: str | None = None) -> dict:
    now = now_ms()
    with read_model.read() as conn:
        scope = _scope(conn, scope_id)
        policy, limits, version = _settings(conn, scope)
        recent = [
            pool_observation.Comparison.model_validate_json(r[0])
            for r in conn.execute(
                """SELECT payload FROM pool_observations WHERE scope=? AND as_of_ms<=?
                   ORDER BY as_of_ms DESC,batch_id DESC LIMIT 100""",
                (scope, now),
            )
        ]
        account = book.read(conn, now_ms=now)
        try:
            allocation = ownership.configured()
        except Conflict:
            allocation = "unknown"
        weekly = pool_signals.week(conn, scope, now)
        queue = _evidence(conn, now)
        prior = [
            json.loads(r[0])
            for r in conn.execute(
                """SELECT receipt FROM pool_commands WHERE scope=?
            AND action IN ('publish','rollback') ORDER BY version DESC LIMIT 2""",
                (_lab(scope),),
            )
        ]
        rollback = (
            prior[1]
            if len(prior) == 2
            else {
                "policy": PaperPolicy.preset().model_dump(mode="json"),
                "limits": Limits(revision="sandbox-r8").model_dump(mode="json"),
            }
            if prior
            else None
        )
        coins = []
        for asset in account["assets"]:
            active = [
                x
                for x in account["legs"]
                if x["asset"] == asset["asset"] and not x["pending"]
            ]
            long = sum(
                (decimal(x["units"]) for x in active if x["side"] == "long"), ZERO
            )
            short = sum(
                (decimal(x["units"]) for x in active if x["side"] == "short"), ZERO
            )
            coins.append(
                {
                    **asset,
                    "long": fmt(long),
                    "short": fmt(short),
                    "legs": len(active),
                    "strategies": [x["strategy_id"] for x in active],
                }
            )
        latest = recent[0] if recent else None
        return {
            "version": 1,
            "scope_id": scope,
            "scope": account["scope"],
            "as_of_ms": now,
            "snapshot_id": account["snapshot_id"],
            "allocation": allocation,
            "entry_veto": ownership.incumbent_hold(),
            "activation_allowed": False,
            "reasons": account["reasons"],
            "available": account["available"],
            "exit_health": account["exit_health"],
            "watcher_ms": account["watcher_ms"],
            "mark_ms": account["mark_ms"],
            "equity_ms": account["equity_ms"],
            "equity": account["equity_usd"],
            "budget": account["budget"],
            "floors": account["floors"],
            "coins": coins,
            "revision": version,
            "policy": policy.model_dump(mode="json"),
            "limits": limits.model_dump(mode="json"),
            "rollback": rollback,
            "evidence": queue,
            "week": weekly,
            "presets": {
                name: PaperPolicy.preset(name).model_dump(mode="json")
                for name in ("faster", "balanced", "stricter")
            },
            "comparison": pool_observation.summarize(recent),
            "latest": latest.model_dump(mode="json") if latest else None,
        }


def detail(scope: str, batch: str, intent: str) -> dict:
    with read_model.read() as conn:
        _scope(conn, scope)
        row = conn.execute(
            "SELECT payload FROM pool_observations WHERE scope=? AND batch_id=?",
            (scope, batch),
        ).fetchone()
        if not row:
            raise LookupError("batch_unavailable")
        record = pool_observation.Comparison.model_validate_json(row[0])
        d = next((x for x in record.decisions if x.intent == intent), None)
        if record.scope != scope or record.batch_id != batch or not d:
            raise LookupError("receipt_unavailable")
        return {
            "version": 1,
            "scope_id": scope,
            "batch_id": batch,
            "at_ms": record.as_of_ms,
            "complete": record.complete,
            "decision": d.model_dump(mode="json"),
            "id": d.key,
            "incumbent": record.incumbent.get(intent),
            "activation_allowed": False,
        }
