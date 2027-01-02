"""Scoped cutover state machine. A rehearsal receipt can never authorize a venue.

Evidence comes from the coordinator with the writer capability. No request DTO
or configuration flag is mapped to a release, reviewer, or reconciliation.
"""

from __future__ import annotations

import json
import sqlite3
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import Field, StrictBool, StrictInt, model_validator

from forven.portfolio import ownership, pool_ledger, pool_lifecycle
from forven.portfolio import pool_commands as commands
from forven.portfolio import pool_protection as protection
from forven.portfolio.ledger import Conflict, event
from forven.portfolio.models import (
    Amount,
    Batch,
    EntryIntent,
    Fraction,
    Frozen,
    Key,
    Millis,
    Number,
    Positive,
    encode,
    identity,
)
from forven.portfolio.ownership import Writer, authorize
from forven.portfolio.pool_models import Decision, Preference, Settings, Terms
from forven.portfolio.pool_paper import DAY

Count = Annotated[StrictInt, Field(ge=0)]
Change = Literal[
    "pilot",
    "renew",
    "cohort",
    "market",
    "leverage",
    "limits",
    "build",
    "reservation",
    "rollback",
]
Control = Literal[
    "pause", "reduce_only", "halt", "flatten", "recover", "resume", "disarm"
]


def contract_key(i: EntryIntent, t: Terms) -> str:
    """Bind all standing sizing and execution constraints. Prices and stage are decision-specific."""
    fixed = t.model_dump(
        mode="json", exclude={"reference", "pinned", "consent_id", "stage", "closes"}
    )
    return identity(
        fixed,
        i.strategy_id,
        i.result_revision,
        i.asset,
        i.timeframe,
        i.family,
        i.cluster,
        i.sizing_mode,
        i.leverage,
        i.cost_revision,
        i.strategy_cap_usd,
    )


class Proposal(Frozen):
    """All amounts and automation rights are explicit. One economic account per proposal."""

    network: Literal["simulation", "mainnet", "testnet"]
    venue: Literal["recording_cross", "hyperliquid_cross", "hyperliquid_unified"]
    account: Key
    epoch: Annotated[StrictInt, Field(gt=0)]
    build: Key
    policy: Key
    mandate: Key
    operator: Key
    incident_contact: Key
    response_plan: Key
    change: Change
    previous: Key | None = None
    restore: Key | None = None
    start_ms: Millis
    expires_ms: Millis
    min_equity: Positive
    max_equity: Positive
    stress_fraction: Fraction
    protection: Key
    max_loss_usd: Positive
    max_cost_bps: Positive
    bindings: dict[Key, Key]
    contracts: dict[Key, Key]
    routes: dict[Key, Key]
    leverage: dict[Key, Positive]
    reservation: Preference | None = None
    automatic_entry: StrictBool
    automatic_graduation: StrictBool
    automatic_demotion: StrictBool
    allow_reopen: StrictBool = False
    paused_exits: StrictBool = False

    @model_validator(mode="after")
    def consistent(self) -> Proposal:
        if (
            (self.network == "simulation") != (self.venue == "recording_cross")
            or not self.bindings
            or set(self.contracts) != set(self.bindings)
            or not self.routes
            or self.routes.keys() != self.leverage.keys()
            or self.min_equity > self.max_equity
            or self.start_ms >= self.expires_ms
            or self.paused_exits
            and not self.allow_reopen
            or any(v < 1 or v % 1 for v in self.leverage.values())
            or max(self.leverage.values()) > 3
            or self.stress_fraction > Decimal(".05")
            or self.change == "pilot"
            and (
                self.stress_fraction > Decimal(".01")
                or self.previous
                or self.reservation
            )
            or self.reservation
            and (
                not self.reservation.cap_usd
                or self.reservation.strategy not in self.bindings
                or self.reservation.asset not in self.routes
                or self.reservation.cap_usd
                > min(self.min_equity * self.stress_fraction, self.max_loss_usd)
                or not self.start_ms
                <= self.reservation.starts_ms
                < self.reservation.expires_ms
                <= self.expires_ms
            )
            or self.change != "pilot"
            and not self.previous
            or (self.change == "rollback") != bool(self.restore)
        ):
            raise ValueError("invalid_release_scope")
        return self

    @property
    def key(self) -> str:
        return identity(
            "simulation-release-v1"
            if self.network == "simulation"
            else "hl-release-v1",
            self,
        )


class Evidence(Frozen):
    proposal: Key
    reviewed_by: Key
    reviewed_ms: Millis
    expires_ms: Millis
    # Each value is the identity of a reviewed artifact, including offline restore.
    inventory: Key
    backup: Key
    restored: Key
    trace: Key
    study: Key
    window_start: Millis
    window_end: Millis
    monitored_ms: Count
    eligible_signals: tuple[Key, ...]
    unexplained: Count
    unauthorized: Count
    duplicates: Count
    missed_stops: Count
    mismatches: Count
    prospective: StrictBool
    preregistered: StrictBool
    complete: StrictBool
    engineering: StrictBool
    economic: StrictBool
    coverage: StrictBool
    recovery: StrictBool
    operator_ui: StrictBool
    isolated_restore: StrictBool
    rollback_compatible: StrictBool
    # Includes every version discovered, including blocked and excluded versions.
    audit: dict[Key, Key]
    fit: dict[Key, Key]
    controls: dict[Key, Key]
    reservation_review: Key | None = None

    def check(self, p: Proposal, now: int) -> None:
        if (
            self.proposal != p.key
            or self.reviewed_by == p.operator
            or not self.window_start
            < self.window_end
            <= self.reviewed_ms
            <= now
            < self.expires_ms
            or not 7 * DAY <= self.monitored_ms <= self.window_end - self.window_start
            or len(set(self.eligible_signals)) < 25
            or self.backup != self.restored
            or any(
                (
                    self.unexplained,
                    self.unauthorized,
                    self.duplicates,
                    self.missed_stops,
                    self.mismatches,
                )
            )
            or not all(
                (
                    self.prospective,
                    self.preregistered,
                    self.complete,
                    self.engineering,
                    self.economic,
                    self.coverage,
                    self.recovery,
                    self.operator_ui,
                    self.isolated_restore,
                    self.rollback_compatible,
                )
            )
            or p.reservation
            and self.reservation_review
            != identity(self.study, p.reservation.key, "review_only")
            or self.controls != p.routes
            or any(
                self.audit.get(k) != v or self.fit.get(k) != v
                for k, v in p.bindings.items()
            )
        ):
            raise Conflict("release_evidence_incomplete")


class Check(Frozen):
    """Independent point-in-time observation of the fake exchange and local journal."""

    account: Key
    epoch: Millis
    at_ms: Millis
    through_ms: Millis
    positions: dict[Key, Number]
    marks: dict[Key, Positive]
    equity: Positive
    orders: tuple[Key, ...]
    protection: dict[Key, Key]
    book: Key
    cursor: Key
    source: Literal["independent_recorder", "hyperliquid_snapshot"]
    complete: StrictBool
    fenced: StrictBool
    history_verified: StrictBool
    carry: tuple[Key, ...] = ()
    incompatible: tuple[Key, ...] = ()


class Handoff(Frozen):
    first: Check
    last: Check
    prior_stopped: StrictBool
    changing_owner: StrictBool
    unresolved: tuple[Key, ...] = ()


def reconcile(conn: sqlite3.Connection, w: Writer, check: Check, now: int) -> None:
    if (
        check.source != ("hyperliquid_snapshot" if w.venue else "independent_recorder")
        or check.account != w.account
        or check.epoch != w.epoch
        or not check.fenced
        or not check.complete
        or not check.history_verified
        or (
            not 0 <= check.at_ms - check.through_ms <= 1000
            if w.venue
            else check.through_ms != check.at_ms
        )
        or now < check.at_ms
        or check.incompatible
        or check.orders
        or check.carry
        or ownership.pending(conn, w.account)
        or conn.execute(
            "SELECT 1 FROM pool_exits WHERE account=?", (w.account,)
        ).fetchone()
    ):
        raise Conflict("unsettled_switch")
    book = pool_ledger.legs(conn, w.account)
    assets = {x.spec.asset for x in book.values()}
    if (
        not assets <= check.positions.keys()
        or any(x.spec.carry for x in book.values())
        or any(pool_ledger.signed(book, a) != v for a, v in check.positions.items())
        or not pool_ledger.inspect(conn, w.account, check.marks)["matched"]
        or protection.identity_of(book) != check.book
    ):
        raise Conflict("book_mismatch")
    protected = {}
    tracked = assets | {
        r[0]
        for r in conn.execute(
            "SELECT asset FROM pool_protection WHERE account=?", (w.account,)
        )
    }
    for asset in tracked:
        if not protection.verified(conn, w.account, asset):
            raise Conflict("switch_unprotected")
        coverage = protection.current(conn, w.account, asset)
        if coverage and coverage.stop:
            protected[asset] = identity(coverage.stop)
    if protected != check.protection:
        raise Conflict("switch_protection_mismatch")


def quiescent(conn: sqlite3.Connection, w: Writer, h: Handoff, now: int) -> None:
    a, b = h.first, h.last
    if (
        not h.prior_stopped
        or h.unresolved
        or b.at_ms - a.at_ms < 60_000
        or b.through_ms - a.through_ms < 60_000
        or not 0 <= now - b.at_ms <= 1_000
        or a.cursor != b.cursor
        or a.book != b.book
        or a.positions != b.positions
        or a.protection != b.protection
        or h.changing_owner
        and not ownership.clean(conn, w.account)
    ):
        raise Conflict("writer_not_quiescent")
    reconcile(conn, w, a, now)
    reconcile(conn, w, b, now)


def active(conn: sqlite3.Connection, scope: str) -> Proposal | None:
    row = conn.execute(
        """SELECT proposal,release FROM pool_mandates WHERE account=?
                    AND retired_ms IS NULL""",
        (scope,),
    ).fetchone()
    if not row:
        return None
    p = Proposal.model_validate_json(row[0])
    if p.key != row[1] or p.account != scope:
        raise Conflict("mandate_corrupt")
    return p


def cycles(conn: sqlite3.Connection, p: Proposal, now: int) -> int:
    """Only fully settled, covered, attributed closes in this review window."""
    installed = conn.execute(
        "SELECT at_ms,retired_ms FROM pool_mandates WHERE account=? AND release=?",
        (p.account, p.key),
    ).fetchone()
    if not installed:
        return 0
    count = 0
    for strategy, payload in conn.execute(
        """SELECT strategy,payload FROM pool_cycles WHERE scope=?
        AND at_ms>=? AND at_ms<?""",
        (
            p.account,
            max(installed[0], p.start_ms),
            min(now + 1, p.expires_ms, installed[1] or now + 1),
        ),
    ):
        item = pool_lifecycle.Cycle.model_validate_json(payload)
        if item.binding != p.bindings.get(strategy) or not item.units:
            continue
        state = pool_lifecycle.get(conn, p.account, strategy)
        if (
            not state
            or state.holds
            or item.forced
            or not item.adverse_usd
            or item.net_usd is None
            or item.cost_usd is None
            or item.budget_usd is None
            or item.cost_usd > item.budget_usd
            or not all(
                (
                    item.arrival_known,
                    item.bounded,
                    item.protected,
                    item.intended_exit,
                    item.reconciled,
                    item.telemetry,
                )
            )
        ):
            raise Conflict("pilot_quality_hold")
        count += 1
    return count


def _dimensions(p: Proposal, q: Proposal) -> set[str]:
    changes = set()
    if (p.network, p.venue, p.account, p.operator, p.mandate) != (
        q.network,
        q.venue,
        q.account,
        q.operator,
        q.mandate,
    ):
        changes.add("account")
    if p.build != q.build:
        changes.add("build")
    if p.bindings != q.bindings or p.contracts != q.contracts:
        changes.add("cohort")
    if p.routes.keys() != q.routes.keys():
        changes.add("market")
    if any(
        (p.leverage[a], p.routes[a]) != (q.leverage[a], q.routes[a])
        for a in p.routes.keys() & q.routes.keys()
    ):
        changes.add("leverage")
    if p.reservation != q.reservation:
        changes.add("reservation")
    fields = (
        "policy",
        "protection",
        "stress_fraction",
        "max_loss_usd",
        "max_cost_bps",
        "min_equity",
        "max_equity",
        "automatic_entry",
        "automatic_graduation",
        "automatic_demotion",
        "allow_reopen",
        "paused_exits",
    )
    if any(getattr(p, k) != getattr(q, k) for k in fields):
        changes.add("limits")
    return changes


EXPANSION_CYCLES = 10


def additive_scope(old: Proposal, new: Proposal, assets: dict[str, str]) -> bool:
    """Only newly added strategies may trade the newly reviewed markets."""
    additions = new.bindings.keys() - old.bindings.keys()
    opened = new.routes.keys() - old.routes.keys()
    if (
        new.change not in ("market", "cohort")
        or new.network == "simulation"
        or new.previous != old.key
        or new.epoch != old.epoch + 1
        or not additions
        or assets.keys() != new.bindings.keys()
        or not old.routes.keys() <= new.routes.keys()
        or not old.bindings.items() <= new.bindings.items()
        or not old.contracts.items() <= new.contracts.items()
        or any(assets[k] not in old.routes for k in old.bindings)
    ):
        return False
    if new.change == "market":
        return (
            bool(opened)
            and _dimensions(old, new) == {"market", "cohort"}
            and {assets[k] for k in additions} == opened
        )
    return _dimensions(old, new) == {"cohort"} and all(
        assets[k] in old.routes for k in additions
    )


def _scope_check(
    conn: sqlite3.Connection, p: Proposal, old: Proposal | None, now: int
) -> None:
    states = {
        row[0]: pool_lifecycle.Progress.model_validate_json(row[1])
        for row in conn.execute(
            "SELECT binding,state FROM pool_lifecycle WHERE scope=?", (p.account,)
        )
    }
    if any(
        (
            k not in states
            or states[k].binding != binding
            or states[k].holds
            or states[k].asset not in p.routes
            or states[k].mandate != p.mandate
        )
        for k, binding in p.bindings.items()
    ):
        raise Conflict("cohort_audit_failed")
    if p.reservation:
        state = states[p.reservation.strategy]
        if (
            state.result != p.reservation.result
            or state.asset != p.reservation.asset
            or conn.execute(
                "SELECT 1 FROM pool_hold_releases WHERE account=? AND preference=?",
                (p.account, p.reservation.key),
            ).fetchone()
        ):
            raise Conflict("reservation_unavailable")
    if p.change == "pilot":
        if old:
            raise Conflict("active_mandate_exists")
        return
    if not old or old.key != p.previous:
        raise Conflict("release_changed")
    if p.change == "renew":
        if _dimensions(old, p):
            raise Conflict("expansion_review_required")
    elif p.network != "simulation" and p.change in ("market", "cohort"):
        if (
            not additive_scope(old, p, {k: states[k].asset for k in p.bindings})
            or cycles(conn, old, now) < EXPANSION_CYCLES
        ):
            raise Conflict("expansion_review_required")
    elif p.change == "rollback":
        row = conn.execute(
            "SELECT proposal FROM pool_mandates WHERE account=? AND release=? AND retired_ms IS NOT NULL",
            (p.account, p.restore),
        ).fetchone()
        if not row or _dimensions(Proposal.model_validate_json(row[0]), p):
            raise Conflict("rollback_target_changed")
    elif _dimensions(old, p) != {p.change} or cycles(conn, old, now) < EXPANSION_CYCLES:
        raise Conflict("expansion_review_required")


@ownership.atomic
def arm(
    conn: sqlite3.Connection,
    w: Writer,
    cmd: commands.Command,
    p: Proposal,
    evidence: Evidence,
    handoff: Handoff,
    actor: str,
    now: int,
) -> commands.Receipt:
    p = Proposal.model_validate(p)
    evidence = Evidence.model_validate(evidence)
    handoff = Handoff.model_validate(handoff)
    if prior := commands.duplicate(conn, w, cmd, actor):
        return prior
    owner = authorize(conn, w, now)
    if (
        owner["state"] != "paused"
        or owner["incident"]
        or w.account != p.account
        or p.network != w.network
        or w.venue is not None
        and p.key != w.venue.release
        or p.epoch != w.epoch
        or p.operator != actor
        or not p.start_ms <= now < p.expires_ms <= owner["expires_ms"]
        or not p.min_equity <= handoff.last.equity <= p.max_equity
        or not p.routes.keys() <= handoff.last.positions.keys()
    ):
        raise Conflict("pilot_not_authorized")
    evidence.check(p, now)
    quiescent(conn, w, handoff, now)
    previous = active(conn, w.account)
    if handoff.changing_owner and w.epoch == 1:
        raise Conflict("fence_before_switch")
    if (
        previous
        and previous.epoch != w.epoch
        and p.change != "renew"
        and not (
            p.network != "simulation"
            and p.change in ("market", "cohort")
            and previous.epoch + 1 == w.epoch
        )
    ):
        raise Conflict("renew_after_fence")
    _scope_check(conn, p, previous, now)
    if previous and (previous.leverage != p.leverage or previous.routes != p.routes):
        for item in pool_ledger.legs(conn, w.account).values():
            coin = item.spec.asset
            if previous.leverage.get(coin) != p.leverage.get(
                coin
            ) or previous.routes.get(coin) != p.routes.get(coin):
                raise Conflict("open_leverage_change")
    if not previous and p.policy != owner["policy"]:
        raise Conflict("policy_changed")
    known = {
        r[0]
        for r in conn.execute(
            "SELECT binding FROM pool_lifecycle WHERE scope=?", (w.account,)
        )
    }
    if not known <= evidence.audit.keys():
        raise Conflict("cohort_audit_incomplete")
    action = (
        "arm" if not previous else "rollback" if p.change == "rollback" else "expand"
    )
    receipt = commands.commit(
        conn, w, cmd, actor, action, p.key, (p, evidence, handoff), now
    )
    conn.execute(
        "UPDATE pool_mandates SET retired_ms=? WHERE account=? AND retired_ms IS NULL",
        (now, w.account),
    )
    conn.execute(
        "INSERT INTO pool_mandates VALUES(?,?,?,?,?,?,?,NULL)",
        (
            w.account,
            p.key,
            w.epoch,
            receipt.version,
            now,
            encode(p),
            encode((evidence, handoff)),
        ),
    )
    conn.execute(
        "UPDATE pool_owners SET policy=?,snapshot_id=? WHERE account=?",
        (p.policy, p.key, w.account),
    )
    if previous:
        for strategy in p.bindings:
            pool_lifecycle.republish(conn, w, strategy, p.policy, now)
    event(
        conn,
        w.account,
        identity("release", p.key),
        "release_paused",
        p.key,
        now,
        now,
        {"proposal": p, "proof": evidence},
    )
    return receipt


class Operation(Frozen):
    action: Control
    reason: Key
    release: Key | None
    check: Check | None = None
    # Required when clearing a latched incident. The old incident stays in the journal.
    resolution: Key | None = None


@ownership.atomic
def control(
    conn: sqlite3.Connection,
    w: Writer,
    cmd: commands.Command,
    op: Operation,
    actor: str,
    now: int,
) -> commands.Receipt:
    if prior := commands.duplicate(conn, w, cmd, actor):
        return prior
    owner = authorize(conn, w, now)
    p = active(conn, w.account)
    if (
        op.release != (p.key if p else None)
        or p
        and p.network != w.network
        or w.venue
        and op.action == "resume"
        and op.release != w.venue.release
    ):
        raise Conflict("release_changed")
    current = owner["state"]
    target = {
        "pause": "paused",
        "reduce_only": "reduce_only",
        "halt": "halted",
        "flatten": "flatten",
        "recover": "paused",
        "resume": "running",
        "disarm": "paused",
    }[op.action]
    if op.action in ("resume", "recover"):
        if not op.check or now - op.check.at_ms > 1000:
            raise Conflict("reconciliation_required")
        reconcile(conn, w, op.check, now)
        if op.action == "recover":
            if current not in ("halted", "reduce_only", "flatten") or not op.resolution:
                raise Conflict("recovery_proof_required")
        else:
            if (
                current != "paused"
                or owner["incident"]
                or not p
                or p.operator != actor
                or p.key != owner["snapshot_id"]
                or p.epoch != w.epoch
                or p.policy != owner["policy"]
                or not p.start_ms <= now < min(p.expires_ms, owner["expires_ms"])
                or not p.min_equity <= op.check.equity <= p.max_equity
                or not p.routes.keys() <= op.check.positions.keys()
            ):
                raise Conflict("resume_unavailable")
            installed = conn.execute(
                "SELECT at_ms,proof FROM pool_mandates WHERE account=? AND release=?",
                (w.account, p.key),
            ).fetchone()
            proof = Evidence.model_validate(json.loads(installed[1])[0])
            proof.check(p, now)
            if (
                op.check.through_ms <= installed[0]
                or op.check.at_ms < owner["last_ms"]
                or op.check.book
                != protection.identity_of(pool_ledger.legs(conn, w.account))
            ):
                raise Conflict("recheck_after_switch")
    elif op.action == "disarm":
        if not p:
            raise Conflict("release_changed")
        if current in ("halted", "reduce_only", "flatten"):
            target = current
    elif (
        (current == "halted" and target != "halted")
        or current in ("reduce_only", "flatten")
        and target == "paused"
    ):
        raise Conflict("recovery_proof_required")
    receipt = commands.commit(conn, w, cmd, actor, op.action, w.account, op, now)
    if op.action == "disarm":
        conn.execute(
            "UPDATE pool_mandates SET retired_ms=? WHERE account=? AND retired_ms IS NULL",
            (now, w.account),
        )
    conn.execute(
        """UPDATE pool_owners SET state=?,incident=CASE WHEN ? THEN NULL ELSE incident END,
                    snapshot_id=CASE WHEN ? THEN NULL ELSE snapshot_id END WHERE account=?""",
        (target, op.action == "recover", op.action == "disarm", w.account),
    )
    event(
        conn,
        w.account,
        identity("posture", receipt.version),
        "posture",
        w.account,
        now,
        now,
        {
            "previous": current,
            "state": target,
            "operation": op,
            "prior_incident": owner["incident"],
        },
    )
    return receipt


class Runtime(Frozen):
    """Independent, fresh evidence from the matching adapter at both order boundaries."""

    release: Key
    build: Key
    snapshot: Key
    checkpoint: Key
    cost_bps: Amount
    routes_certified: StrictBool
    authority_current: StrictBool
    recovery_available: StrictBool


def evidence_current(conn: sqlite3.Connection, p: Proposal, now: int) -> Evidence:
    proof = conn.execute(
        "SELECT proof FROM pool_mandates WHERE account=? AND release=? AND retired_ms IS NULL",
        (p.account, p.key),
    ).fetchone()
    if not proof:
        raise Conflict("release_authority_missing")
    evidence = Evidence.model_validate(json.loads(proof[0])[0])
    evidence.check(p, now)
    return evidence


def wire_deadline(conn: sqlite3.Connection, p: Proposal, now: int) -> int:
    """An IOC that can add physical exposure must expire with its earliest permission."""
    return min(
        p.expires_ms, evidence_current(conn, p, now).expires_ms, (now // DAY + 1) * DAY
    )


def check_entry(
    conn: sqlite3.Connection,
    w: Writer,
    runtime: Runtime | None,
    batch: Batch,
    settings: Settings,
    decisions: tuple[Decision, ...],
    now: int,
    *,
    reopening: bool = False,
    continuing: bool = False,
) -> Proposal:
    """A virtual close can increase physical exposure. It needs a separate mandate."""
    from forven.portfolio.pool_health import Checkpoint, cursor

    owner = authorize(
        conn,
        w,
        now,
        effect="exit" if reopening else "open",
        increases_net=reopening,
        continuing_exit=continuing,
    )
    p = active(conn, w.account)
    s = batch.snapshot
    if (
        not runtime
        or not p
        or p.epoch != w.epoch
        or (
            not p.allow_reopen or owner["state"] == "paused" and not p.paused_exits
            if reopening
            else not p.automatic_entry
        )
        or not w.accepts(batch)
        or p.network != w.network
        or w.venue is not None
        and p.key != w.venue.release
        or s.halted
        or not s.reconciled
        or not s.exits_verified
        or s.issues
        or not batch.policy.effective_ms <= now < batch.policy.expires_ms
        or not 0 <= now - s.as_of_ms <= batch.policy.max_age_ms
        or p.key != owner["snapshot_id"]
        or runtime.release != p.key
        or p.build != runtime.build
        or p.policy != identity(batch.policy, settings.limits)
        or p.protection != identity(settings.limits, batch.policy.gap_fraction)
        or not p.start_ms <= now < p.expires_ms
        or settings.limits.total > p.stress_fraction
        or not p.min_equity <= s.equity_usd <= p.max_equity
        or runtime.cost_bps > p.max_cost_bps
        or not runtime.routes_certified
        or not runtime.authority_current
        or not runtime.recovery_available
        or runtime.snapshot != s.snapshot_id
    ):
        raise Conflict("release_authority_missing")
    evidence_current(conn, p, now)
    row = conn.execute(
        "SELECT detail FROM pool_marks WHERE account=?", (w.account,)
    ).fetchone()
    if not row:
        raise Conflict("account_mark_missing")
    mark = Checkpoint.model_validate_json(row[0])
    f = mark.performance
    if (
        runtime.checkpoint != identity(mark)
        or mark.item.account != w.account
        or mark.ledger_cursor != cursor(conn, w.account)
        or not 0 <= now - f.through_ms <= 1_000
        or f.through_ms // DAY != now // DAY
        or mark.item.equity != s.equity_usd
        or s.high_water_usd < f.shares * f.peak
        or s.start_usd < f.shares * f.day
        or s.daily_floor_usd < f.shares * f.day * (1 - settings.limits.day_loss)
        or s.drawdown_floor_usd < f.shares * f.peak * (1 - settings.limits.drawdown)
        or any(mark.item.prices.get(m.asset) != m.mark for m in s.markets)
    ):
        raise Conflict("account_mark_changed")
    if any(p.routes.get(r.asset) != identity(r) for r in settings.routes) or any(
        p.leverage.get(m.asset) != m.coin_leverage for m in s.markets
    ):
        raise Conflict("route_changed")
    intents = {i.intent_id: i for i in batch.intents}
    for d in decisions:
        if d.status != "accepted":
            continue
        state = pool_lifecycle.get(conn, w.account, d.strategy)
        if (
            not state
            or p.bindings.get(d.strategy) != state.binding
            or state.mandate != p.mandate
            or d.intent not in intents
            or d.intent not in settings.requests
            or p.contracts.get(d.strategy)
            != contract_key(intents[d.intent], settings.requests[d.intent])
            or d.asset not in p.routes
            or d.after.get("pool_stress") > p.max_loss_usd
            or not d.fit.selected
            or d.fit.selected.cost_per_unit * 10000
            > p.max_cost_bps * settings.requests[d.intent].reference
            or not p.allow_reopen
            and any(coin.long_units and coin.short_units for coin in d.after.coins)
        ):
            raise Conflict("signal_outside_release")
    return p


def supervise(
    conn: sqlite3.Connection, w: Writer, now: int, runtime: Runtime | None
) -> tuple[str, ...]:
    """Record an immediate hold. A later clean poll never resumes trading."""
    owner = authorize(conn, w, now)
    p = active(conn, w.account)
    issues = []
    if (
        not p
        or p.epoch != w.epoch
        or not p.start_ms <= now < min(p.expires_ms, owner["expires_ms"])
    ):
        issues.append("release_expired")
    if not p or not runtime or p.key != runtime.release or p.build != runtime.build:
        issues.append("release_changed")
    elif not all(
        (
            runtime.authority_current,
            runtime.routes_certified,
            runtime.recovery_available,
        )
    ):
        issues.append("authority_withdrawn")
    elif runtime.cost_bps > p.max_cost_bps:
        issues.append("cost_drift")
    if p:
        try:
            evidence_current(conn, p, now)
        except (Conflict, ValueError):
            issues.append("release_evidence_expired")
    if issues and owner["state"] == "running":
        ownership.advance(conn, w, now, incident=issues[0])
    return tuple(issues)
