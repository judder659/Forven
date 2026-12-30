"""Versioned access to the shared simulated book and trial accounting.

Entry authority is independent of exit management. The aggregate is keyed by
account and strategy so a tier change or cash flow cannot reset drawdown.
"""

from __future__ import annotations

import sqlite3
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import Field, StrictBool, StrictInt

from forven.portfolio import pool_commands as commands
from forven.portfolio.ledger import Conflict, event
from forven.portfolio.models import (
    Amount,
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
from forven.portfolio.ownership import (
    Writer,
    advance,
    atomic,
    authorize,
    pending,
    transaction,
)
from forven.portfolio.pool_models import Decision, Fit, Route, Terms, unsized_return
from forven.portfolio.pool_paper import Prerequisites, review, tracking
from forven.portfolio.sizing import ONE, ZERO


class Access(Frozen):
    """Produced by the current account, strategy and operator gates at each boundary."""

    scope: Key
    binding: Key
    policy: Key
    mandate: Key
    effective_ms: Millis
    expires_ms: Millis
    gate_revision: Key
    blockers: tuple[Key, ...]
    entry_allowed: StrictBool
    authorized_tiers: tuple[Fraction, ...]
    normal_allowed: StrictBool
    graduation_allowed: StrictBool
    demotion_allowed: StrictBool
    # A migrated book keeps the incumbent target and proof rather than being auto-upgraded.
    migrated_normal: StrictBool = False

    @property
    def exception_allowed(self) -> bool:
        """A continuation review can require a verified cycle, never skip it."""
        return self.normal_allowed and not self.gate_revision.startswith("prior-v1.")


class ReviewLimits(Frozen):
    """Maximum approved risk for the next independent normal-only signal."""

    decision: Key
    observed_ms: Millis
    bar_ms: Millis
    side: Literal["long", "short"]
    scope: Key
    units: Positive
    notional: Positive
    initial: Amount
    forward: Amount
    stress: Amount
    costs: Amount
    min_entry: Positive
    min_exit: Positive
    tiers: tuple[Fraction, ...]

    def permits(self, access: Access, side: str, bar_ms: int, fit: Fit) -> bool:
        n = fit.normal
        return bool(
            n
            and fit.selected == n
            and not n.blockers
            and n.tier == ONE
            and fit.status == "normal_only"
            and side == self.side
            and bar_ms > self.bar_ms
            and identity(access) == self.scope
            and n.units <= self.units
            and n.notional <= self.notional
            and n.initial <= self.initial
            and n.forward <= self.forward
            and n.stress <= self.stress
            and n.units * n.cost_per_unit <= self.costs
            and (n.min_entry, n.min_exit) == (self.min_entry, self.min_exit)
            and tuple(t.tier for t in fit.trials) == self.tiers
            and all(
                set(t.blockers) <= {"minimum_entry", "minimum_exit"}
                and (t.blockers or t.units >= n.units)
                for t in fit.trials
            )
        )


class ExceptionGrant(Frozen):
    request_id: Key
    risk_digest: Key
    expires_ms: Millis
    used_intent: Key | None = None
    limits: ReviewLimits | None = None


class Progress(Frozen):
    binding: Key
    strategy: Key
    result: Key
    asset: Key
    contract: Key
    policy: Key
    mandate: Key
    enrolled_ms: Millis
    approved_drawdown_usd: Positive
    required: Annotated[StrictInt, Field(ge=1, le=5)]
    stage: Literal["select", "trial", "exception", "verified", "normal", "paper"]
    pinned: Fraction | None = None
    grant: ExceptionGrant | None = None
    credited: int = 0
    last_close_ms: Millis | None = None
    total_usd: Number = ZERO
    total_r: Number = ZERO
    peak_r: Amount = ZERO
    cost_overruns: int = 0
    holds: tuple[Key, ...] = ()
    revision: int = 0
    inherited_from: Key | None = None
    inherited_ceiling_usd: Positive | None = None


def get(conn: sqlite3.Connection, scope: str, strategy: str) -> Progress | None:
    row = conn.execute(
        "SELECT version,state FROM pool_lifecycle WHERE scope=? AND binding=?",
        (scope, strategy),
    ).fetchone()
    if not row:
        return None
    state = Progress.model_validate_json(row[1])
    if state.strategy != strategy or state.revision != row[0]:
        raise Conflict("lifecycle_corrupt")
    return state


def _save(
    conn: sqlite3.Connection, scope: str, state: Progress, now: int, kind: str
) -> Progress:
    transaction(conn)
    version = state.revision + 1
    state = Progress.model_validate({**state.model_dump(), "revision": version})
    changed = conn.execute(
        """INSERT INTO pool_lifecycle VALUES(?,?,?,?)
            ON CONFLICT(scope,binding) DO UPDATE SET version=excluded.version,state=excluded.state
            WHERE pool_lifecycle.version=excluded.version-1""",
        (scope, state.strategy, version, encode(state)),
    )
    if not changed.rowcount:
        raise Conflict("stale_lifecycle")
    event(
        conn,
        scope,
        identity("life", state.strategy, version),
        kind,
        state.strategy,
        now,
        now,
        {"state": state},
    )
    return state


def _gate(conn: sqlite3.Connection, writer: Writer, access: Access, now: int) -> None:
    row = authorize(conn, writer, now)
    if (
        writer.account != access.scope
        or row["policy"] != access.policy
        or not access.effective_ms <= now < min(row["expires_ms"], access.expires_ms)
        or access.blockers
        or not access.entry_allowed
    ):
        raise Conflict("entry_authority_missing")


def enroll(
    conn: sqlite3.Connection,
    writer: Writer,
    access: Access,
    gate: Prerequisites,
    drawdown_usd: Decimal,
    now: int,
    *,
    reviewed_ms: int | None = None,
) -> Progress:
    _gate(conn, writer, access, now)
    spec = tracking(conn, writer.account, access.binding)
    if get(conn, writer.account, spec.strategy):
        raise Conflict("already_enrolled")
    at = now if reviewed_ms is None else reviewed_ms
    if at != now and (not writer.venue or not 0 <= now - at <= 60_000):
        raise Conflict("paper_review_stale")
    scored = review(conn, writer.account, spec.key, at, gate)
    if not scored.qualified or access.migrated_normal:
        raise Conflict("qualification_required")
    state = Progress(
        binding=spec.key,
        strategy=spec.strategy,
        result=spec.result,
        contract=spec.contract,
        policy=access.policy,
        asset=spec.asset,
        mandate=access.mandate,
        approved_drawdown_usd=drawdown_usd,
        enrolled_ms=now,
        required=spec.policy.required_cycles,
        stage="select",
    )
    advance(conn, writer, now)
    return _save(conn, writer.account, state, now, "pool_enrolled")


def require(
    conn: sqlite3.Connection, writer: Writer, strategy: str, access: Access, now: int
) -> Progress:
    _gate(conn, writer, access, now)
    state = get(conn, writer.account, strategy)
    if (
        not state
        or state.binding != access.binding
        or state.holds
        or state.mandate != access.mandate
        or state.policy != access.policy
        or state.enrolled_ms > now
    ):
        raise Conflict("lifecycle_hold")
    return state


def republish(
    conn: sqlite3.Connection, writer: Writer, strategy: str, policy: str, now: int
) -> None:
    """Preserve all realized losses and tier evidence. Revoke any unspent exception."""
    authorize(conn, writer, now)
    state = get(conn, writer.account, strategy)
    if not state:
        raise Conflict("lifecycle_hold")
    updates: dict = {"policy": policy}
    if state.grant and not state.grant.used_intent:
        updates.update(stage="select", grant=None)
    _save(
        conn,
        writer.account,
        state.model_copy(update=updates),
        now,
        "access_republished",
    )


def _risk_digest(state: Progress, decision: Decision, access: Access) -> str:
    return identity(
        state.binding,
        state.strategy,
        state.mandate,
        decision.asset,
        decision.side,
        decision.policy,
        decision.fit.normal,
        decision.fit.trials,
        identity(access),
    )


def exception_facts(
    state: Progress,
    access: Access,
    d: Decision,
    expires_ms: int,
    now: int,
    ttl: int,
    *,
    recorded_ms: int | None = None,
) -> dict:
    if (
        state.stage != "select"
        or state.pinned
        or state.grant
        or state.binding != access.binding
        or not access.exception_allowed
        or d.strategy != state.strategy
        or d.asset != state.asset
        or d.fit.status != "normal_only"
        or not d.fit.normal
        or d.fit.normal.blockers
        or not d.fit.trials
        or d.reasons != ("normal_only",)
        or any(
            set(t.blockers) - {"minimum_entry", "minimum_exit"}
            or (not t.blockers and t.units < d.fit.normal.units)
            for t in d.fit.trials
        )
        or not now < expires_ms <= min(access.expires_ms, now + min(ttl, 86_400_000))
        or (
            now >= d.expires_ms
            if recorded_ms is None
            else not (
                d.bar_ms <= recorded_ms < d.expires_ms
                and 0 <= now - recorded_ms <= min(ttl, 600_000)
            )
        )
    ):
        raise Conflict("normal_exception_unavailable")
    n = d.fit.normal
    extra = {}
    if recorded_ms is not None:
        # This is an immutable review of a refused decision. The order has
        # expired and can never be sent. A later signal must pass all gates.
        extra["limits"] = ReviewLimits(
            decision=d.key,
            observed_ms=recorded_ms,
            bar_ms=d.bar_ms,
            side=d.side,
            scope=identity(access),
            units=n.units,
            notional=n.notional,
            initial=n.initial,
            forward=n.forward,
            stress=n.stress,
            costs=n.units * n.cost_per_unit,
            min_entry=n.min_entry,
            min_exit=n.min_exit,
            tiers=tuple(t.tier for t in d.fit.trials),
        )
    return {
        **extra,
        "risk": identity("individual_consent", extra["limits"])
        if extra
        else _risk_digest(state, d, access),
        "decision": d.key,
        "expires_ms": expires_ms,
        "version": state.revision,
        "authority": identity(access),
    }


def grant(
    conn: sqlite3.Connection,
    writer: Writer,
    actor: str,
    cmd: commands.Command,
    access: Access,
    decision: Decision,
    expires_ms: int,
    now: int,
    ttl: int,
    *,
    recorded_ms: int | None = None,
) -> commands.Receipt:
    if receipt := commands.duplicate(conn, writer, cmd, actor):
        return receipt
    state = require(conn, writer, decision.strategy, access, now)
    if (recorded_ms is not None) != (writer.venue is not None):
        raise Conflict("consent_review_source")
    facts = exception_facts(
        state, access, decision, expires_ms, now, ttl, recorded_ms=recorded_ms
    )
    receipt = commands.commit(
        conn, writer, cmd, actor, "exception", state.binding, facts, now
    )
    permission = ExceptionGrant(
        request_id=cmd.request_id,
        risk_digest=facts["risk"],
        expires_ms=expires_ms,
        limits=facts.get("limits"),
    )
    _save(
        conn,
        writer.account,
        state.model_copy(update={"grant": permission, "stage": "exception"}),
        now,
        "one_cycle_only",
    )
    return receipt


def revoke(
    conn: sqlite3.Connection,
    writer: Writer,
    actor: str,
    cmd: commands.Command,
    strategy: str,
    now: int,
) -> commands.Receipt:
    if receipt := commands.duplicate(conn, writer, cmd, actor):
        return receipt
    state = get(conn, writer.account, strategy)
    if not state or not state.grant or state.grant.used_intent:
        raise Conflict("unspent_consent_required")
    receipt = commands.commit(
        conn, writer, cmd, actor, "revoke", state.binding, state, now
    )
    _save(
        conn,
        writer.account,
        state.model_copy(update={"grant": None, "stage": "select"}),
        now,
        "consent_revoked",
    )
    return receipt


def retire_review(
    conn: sqlite3.Connection, writer: Writer, state: Progress, now: int
) -> Progress:
    """Revoke stale or materially changed approval without authorizing a replacement."""
    authorize(conn, writer, now)
    if (
        not writer.venue
        or not state.grant
        or not state.grant.limits
        or state.grant.used_intent
    ):
        raise Conflict("unspent_venue_consent_required")
    return _save(
        conn,
        writer.account,
        state.model_copy(update={"stage": "select", "grant": None}),
        now,
        "review_retired",
    )


def discard_unsent(
    conn: sqlite3.Connection, writer: Writer, strategy: str, intent: str, now: int
) -> None:
    """An abandoned request returns to paper. The exception cannot move to another signal."""
    authorize(conn, writer, now)
    state = get(conn, writer.account, strategy)
    if not state or not state.grant or state.grant.used_intent != intent:
        return
    row = conn.execute(
        """SELECT state,sent_ms FROM pool_orders WHERE account=? AND intent=?""",
        (writer.account, intent),
    ).fetchone()
    if not row or not (
        row[0] == "abandoned"
        and row[1] is None
        or writer.venue
        and row[0] == "withheld"
        and row[1] is not None
    ):
        raise Conflict("send_possible")
    _save(
        conn,
        writer.account,
        state.model_copy(update={"grant": None, "stage": "select"}),
        now,
        "consent_retired",
    )


def check_entry(
    conn: sqlite3.Connection,
    writer: Writer,
    access: Access,
    d: Decision,
    terms: Terms,
    intent: EntryIntent,
    route: Route,
    now: int,
    *,
    claim: bool = False,
) -> Progress:
    """Validate a reservation or its exact send. Never derive authority from Terms.stage."""
    state = require(conn, writer, d.strategy, access, now)
    size = d.fit.selected
    if (
        not size
        or d.status != "accepted"
        or now >= d.expires_ms
        or d.terms_digest != identity(intent, terms, route)
        or d.intent != intent.intent_id
        or d.asset != state.asset
        or identity(terms.contract) != state.contract
        or terms.contract.key != (d.strategy, state.result)
        or state.last_close_ms is not None
        and d.bar_ms <= state.last_close_ms
    ):
        raise Conflict("entry_contract_changed")
    rules = terms.contract.position_rules
    if not rules:
        raise Conflict("position_rules_missing")
    if (
        state.inherited_ceiling_usd is not None
        and intent.strategy_cap_usd > state.inherited_ceiling_usd
    ):
        raise Conflict("inherited_ceiling_exceeded")
    if terms.contract.mode == "kelly" and terms.closes != gross_history(
        conn, writer.account, state, intent.cutoff_ms
    ):
        raise Conflict("kelly_path_changed")
    if intent.stage != ("graduated" if state.stage == "normal" else "probation"):
        raise Conflict("stage_mismatch")
    if hold := rules.entry_hold(now, state.last_close_ms):
        raise Conflict(hold)
    if (size.tier < ONE and size.tier not in access.authorized_tiers) or (
        size.tier == ONE
        and (
            not access.normal_allowed
            or state.stage != "normal"
            and not access.exception_allowed
        )
    ):
        raise Conflict("tier_not_authorized")
    if state.stage == "select" and terms.stage == "select" and size.tier < ONE:
        if claim:
            state = _save(
                conn,
                writer.account,
                state.model_copy(update={"stage": "trial", "pinned": size.tier}),
                now,
                "trial_pinned",
            )
    elif (
        state.stage == "trial"
        and size.tier == state.pinned
        and (terms.stage == "trial" or not claim and terms.stage == "select")
    ):
        pass
    elif state.stage == "exception" and state.grant and terms.stage == "exception":
        permit = state.grant
        if (
            now >= permit.expires_ms
            or permit.request_id != terms.consent_id
            or d.fit.status != "normal_only"
            or (
                not permit.limits
                or permit.risk_digest != identity("individual_consent", permit.limits)
                or not permit.limits.permits(access, d.side, d.bar_ms, d.fit)
                if writer.venue
                else permit.risk_digest != _risk_digest(state, d, access)
            )
            or (
                permit.used_intent is not None
                if claim
                else permit.used_intent != d.intent
            )
        ):
            raise Conflict("consent_changed")
        if claim:
            state = _save(
                conn,
                writer.account,
                state.model_copy(
                    update={
                        "grant": permit.model_copy(update={"used_intent": d.intent})
                    }
                ),
                now,
                "consent_claimed",
            )
    elif state.stage != "normal" or terms.stage != "normal" or size.tier != ONE:
        raise Conflict("stage_mismatch")
    return state


class Cycle(Frozen):
    """One closed leg after all partials. Dollar values include fees and funding."""

    cycle_id: Key
    binding: Key
    closed_ms: Millis
    units: Amount
    adverse_usd: Amount | None
    net_usd: Number | None
    cost_usd: Number | None
    budget_usd: Amount | None
    arrival_known: StrictBool
    bounded: StrictBool
    protected: StrictBool
    intended_exit: StrictBool
    reconciled: StrictBool
    telemetry: StrictBool
    forced: StrictBool = False
    gross_return: Number | None = None
    opening_value: Positive | None = None
    strategy_leverage: Positive | None = None


def gross_history(
    conn: sqlite3.Connection, scope: str, state: Progress, cutoff: int
) -> tuple[Decimal, ...]:
    """The kernel calls these gross returns. They include leverage, fees and funding.

    Wait for the settlement receipt. Later corrections affect only later inputs.
    Inherited closes can carry an independently attested return. Without the
    original denominator they cannot accept a correction for Kelly sizing.
    """
    received = dict(
        conn.execute(
            """SELECT event_id,received_ms FROM portfolio_events WHERE scope=? AND subject=?
           AND kind IN ('cycle_closed','cycle_cash_correction')""",
            (scope, state.strategy),
        )
    )
    adjustments: dict[str, Decimal] = {}
    for cid, external_id, delta in conn.execute(
        "SELECT cycle_id,external_id,delta FROM pool_corrections WHERE scope=? AND strategy=?",
        (scope, state.strategy),
    ):
        seen = received.get(identity("pool_correction", external_id))
        if seen is None:
            raise Conflict("kelly_correction_unverified")
        if seen <= cutoff:
            adjustments[cid] = adjustments.get(cid, ZERO) + Decimal(delta)
    rows = conn.execute(
        """SELECT payload FROM pool_cycles WHERE scope=? AND strategy=? AND at_ms<=?
                           ORDER BY at_ms,cycle_id""",
        (scope, state.strategy, cutoff),
    )
    returns = []
    for row in rows:
        item = Cycle.model_validate_json(row[0])
        if not item.units or item.forced or item.binding != state.binding:
            continue
        observed = received.get(identity("pool_cycle", state.strategy, item.cycle_id))
        if observed is None and not state.inherited_from:
            raise Conflict("kelly_settlement_missing")
        if observed is not None and observed > cutoff:
            continue
        if (
            not item.reconciled
            or not item.telemetry
            or item.net_usd is None
            or item.gross_return is None
        ):
            raise Conflict("kelly_history_unverified")
        delta = adjustments.get(item.cycle_id, ZERO)
        if item.opening_value and item.strategy_leverage:
            expected = unsized_return(
                item.net_usd, item.opening_value, item.strategy_leverage
            )
            if expected != item.gross_return:
                raise Conflict("kelly_return_changed")
            returns.append(
                unsized_return(
                    item.net_usd + delta, item.opening_value, item.strategy_leverage
                )
            )
        elif delta or observed is not None:
            raise Conflict("kelly_basis_unknown")
        else:
            returns.append(item.gross_return)
    return tuple(returns)


def _totals(conn: sqlite3.Connection, scope: str, state: Progress) -> dict:
    rows = conn.execute(
        """SELECT payload FROM pool_cycles WHERE scope=? AND strategy=?
                         ORDER BY at_ms,cycle_id""",
        (scope, state.strategy),
    )
    extra: dict[str, Decimal] = {}
    for cid, delta in conn.execute(
        "SELECT cycle_id,delta FROM pool_corrections WHERE scope=? AND strategy=?",
        (scope, state.strategy),
    ):
        extra[cid] = extra.get(cid, ZERO) + Decimal(delta)
    total_r = peak = total_usd = ZERO
    over = 0
    stops = list(state.holds)
    for row in rows:
        item = Cycle.model_validate_json(row[0])
        if item.forced or not item.units:
            continue
        if not item.adverse_usd or item.net_usd is None:
            stops.append("cycle_risk_missing")
            continue
        change = extra.get(item.cycle_id, ZERO)
        dollars = item.net_usd + change
        total_usd += dollars
        total_r += dollars / item.adverse_usd
        peak = max(peak, total_r)
        if total_r <= -5:
            stops.append("loss_five_r")
        if peak - total_r >= 10:
            stops.append("drawdown_ten_r")
        if total_usd <= -state.approved_drawdown_usd / 2:
            stops.append("strategy_dollar_limit")
        if (
            item.cost_usd is not None
            and item.budget_usd is not None
            and item.telemetry
            and item.arrival_known
        ):
            over = over + 1 if item.cost_usd - change > item.budget_usd else 0
            if over >= 3:
                stops.append("three_cost_overruns")
    return {
        "total_usd": total_usd,
        "total_r": total_r,
        "peak_r": peak,
        "cost_overruns": over,
        "holds": tuple(dict.fromkeys(stops)),
    }


def settle(
    conn: sqlite3.Connection, writer: Writer, strategy: str, item: Cycle, now: int
) -> Progress:
    authorize(conn, writer, now)
    scope = writer.account
    state = get(conn, scope, strategy)
    if (
        not state
        or item.binding != state.binding
        or not state.enrolled_ms <= item.closed_ms <= now
    ):
        raise Conflict("cycle_binding")
    row = conn.execute(
        "SELECT payload FROM pool_cycles WHERE scope=? AND strategy=? AND cycle_id=?",
        (scope, strategy, item.cycle_id),
    ).fetchone()
    if row:
        if row[0] != encode(item):
            raise Conflict("cycle_changed")
        return state
    conn.execute(
        "INSERT INTO pool_cycles VALUES(?,?,?,?,?)",
        (scope, strategy, item.cycle_id, item.closed_ms, encode(item)),
    )
    changes = _totals(conn, scope, state)
    issues = list(changes["holds"])
    if item.forced:
        issues.append("emergency_adjustment")
    elif item.units:
        if not item.protected:
            issues.append("protection_failed")
        if (
            not item.arrival_known
            or not item.telemetry
            or item.cost_usd is None
            or item.budget_usd is None
        ):
            issues.append("telemetry_missing")
        if not item.intended_exit or not item.bounded or not item.reconciled:
            issues.append("execution_divergence")
        if state.last_close_ms and item.closed_ms <= state.last_close_ms:
            issues.append("non_sequential_cycle")
        changes["last_close_ms"] = max(state.last_close_ms or 0, item.closed_ms)
        if state.stage in ("trial", "exception") and not issues:
            credit = state.credited + 1
            changes["credited"] = credit
            if credit >= state.required or state.stage == "exception":
                changes["stage"] = "verified"
    elif state.stage == "exception":
        # A submitted one-use exception cannot authorize a later signal, even on no fill.
        changes.update({"grant": None, "stage": "select"})
    changes["holds"] = tuple(dict.fromkeys(issues))
    event(
        conn,
        scope,
        identity("pool_cycle", strategy, item.cycle_id),
        "cycle_closed",
        strategy,
        item.closed_ms,
        now,
        {"cycle": item},
    )
    advance(conn, writer, now)
    return _save(conn, scope, state.model_copy(update=changes), now, "trial_progress")


def correct_cash(
    conn: sqlite3.Connection,
    writer: Writer,
    strategy: str,
    cycle_id: str,
    external_id: str,
    delta: Decimal,
    now: int,
) -> Progress:
    """Correct a reconciled fee/funding posting without another close or denominator."""
    authorize(conn, writer, now)
    scope = writer.account
    state = get(conn, scope, strategy)
    if (
        not state
        or not delta.is_finite()
        or not conn.execute(
            "SELECT 1 FROM pool_cycles WHERE scope=? AND strategy=? AND cycle_id=?",
            (scope, strategy, cycle_id),
        ).fetchone()
    ):
        raise Conflict("cycle_missing")
    if not event(
        conn,
        scope,
        identity("pool_correction", external_id),
        "cycle_cash_correction",
        strategy,
        0,
        now,
        {"cycle_id": cycle_id, "delta": delta, "external_id": external_id},
    ):
        return state
    conn.execute(
        "INSERT INTO pool_corrections VALUES(?,?,?,?,?)",
        (scope, strategy, cycle_id, external_id, str(delta)),
    )
    advance(conn, writer, now)
    return _save(
        conn,
        scope,
        state.model_copy(update=_totals(conn, scope, state)),
        now,
        "corrected_cycle",
    )


def graduate(
    conn: sqlite3.Connection, writer: Writer, strategy: str, access: Access, now: int
) -> Progress:
    """This permission is distinct from trial entry and covers future independent signals."""
    state = require(conn, writer, strategy, access, now)
    _transition_allowed(conn, writer, state, access, now, up=True)
    if (
        not access.graduation_allowed
        or not access.normal_allowed
        or state.stage != "verified"
        or not state.credited
    ):
        raise Conflict("graduation_not_authorized")
    advance(conn, writer, now)
    return _save(
        conn,
        writer.account,
        state.model_copy(update={"stage": "normal", "grant": None}),
        now,
        "normal_authorized",
    )


def _transition_allowed(
    conn: sqlite3.Connection,
    w: Writer,
    state: Progress,
    access: Access,
    now: int,
    *,
    up: bool,
) -> None:
    """Automatic changes have separate rights and are restricted to a flat strategy."""
    from forven.portfolio.pool_ledger import legs
    from forven.portfolio.pool_rollout import active, evidence_current

    owner = authorize(conn, w, now)
    p = active(conn, w.account)
    if (
        not p
        or not (p.automatic_graduation if up else p.automatic_demotion)
        or p.epoch != w.epoch
        or access.scope != w.account
        or access.binding != state.binding
        or owner["policy"] != p.policy
        or p.policy != access.policy
        or state.policy != access.policy
        or access.mandate != p.mandate
        or p.mandate != state.mandate
        or p.key != owner["snapshot_id"]
        or up
        and (owner["incident"] or owner["state"] != "running")
        or not max(access.effective_ms, p.start_ms)
        <= now
        < min(p.expires_ms, access.expires_ms, owner["expires_ms"])
        or p.bindings.get(state.strategy) != state.binding
        or pending(conn, w.account)
        or any(
            x.spec.strategy == state.strategy for x in legs(conn, w.account).values()
        )
    ):
        raise Conflict("graduation_not_authorized" if up else "demotion_not_authorized")
    evidence_current(conn, p, now)


@atomic
def demote(
    conn: sqlite3.Connection, w: Writer, strategy: str, access: Access, now: int
) -> Progress:
    """Return the simulation mandate to paper. Past losses and proof remain immutable."""
    state = get(conn, w.account, strategy)
    if (
        not state
        or not state.holds
        or not access.demotion_allowed
        or state.stage == "paper"
    ):
        raise Conflict("demotion_not_authorized")
    _transition_allowed(conn, w, state, access, now, up=False)
    advance(conn, w, now)
    return _save(
        conn,
        w.account,
        state.model_copy(update={"stage": "paper", "grant": None}),
        now,
        "demoted_to_paper",
    )
