"""Translate the original, version-bound research record into prospective paper checks.

The cache and its display fields are diagnostic. Only a fresh incumbent review,
a matching promotion artifact, the current sealed verdict and a verified route
can become evidence. Nothing here submits a study, arms an account or sends an
order. No caller-supplied 'eligible' flag participates in the decision.
"""

from __future__ import annotations

import sqlite3
from decimal import localcontext
from typing import Any, Literal

from pydantic import Field, StrictBool

from forven.live_pool import admit
from forven.portfolio import pool_lifecycle as life
from forven.portfolio import pool_paper as paper
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import (
    Amount,
    Batch,
    EntryIntent,
    Frozen,
    Key,
    Millis,
    Number,
    identity,
)
from forven.portfolio.ownership import Writer
from forven.portfolio.pool_models import Settings, Terms
from forven.portfolio.sizing import decimal


class Basis(Frozen):
    version: Literal[1] = 1
    strategy: Key
    result: Key
    engine: Key
    source: Key
    asset: Key
    timeframe: Key
    accepted_pace: Amount | None
    coverage: Number | None
    paper_coverage: Number | None
    paper_trades: int = Field(strict=True, ge=0)
    multiple: Amount
    alternative: int = Field(strict=True, ge=0, le=1000)
    binding_verified: StrictBool
    checks: dict[Key, Literal["pass", "hold", "fail"]]
    reasons: dict[Key, Key]
    robustness_required: StrictBool
    digest: Key

    def matches(self, t: paper.Tracking) -> bool:
        return (
            self.strategy,
            self.result,
            self.engine,
            self.source,
            self.asset,
            self.timeframe,
            self.accepted_pace,
        ) == (t.strategy, t.result, t.engine, t.source, t.asset, t.timeframe, t.pace)


def capture(
    strategy: str,
    contract: dict[str, Any],
    asset: str,
    checks: list[dict[str, Any]],
    pace: float | None,
    coverage: float | None,
    moves: dict[str, Any],
    minimum: float,
    alternative: int,
    robustness_required: bool,
) -> dict[str, Any] | None:
    """One small read-only projection. Cache no params, credential or source text."""
    if (
        not contract.get("result_id")
        or contract.get("paper_only")
        or not contract.get("engine_version")
        or not contract.get("params_hash")
        or not contract.get("execution_identity")
        or contract.get("asset") != asset
        or not contract.get("timeframe")
        or contract.get("execution_model") != "shared_kernel"
    ):
        return None
    try:
        status = {
            x["key"]: (
                "pass"
                if x.get("ok") is True
                else "fail"
                if x.get("ok") is False
                else "hold"
            )
            for x in checks
        }
        if len(status) != len(checks):
            return None
        reasons = {
            x["key"]: x.get("code") or x["key"]
            for x in checks
            if x.get("ok") is not True
        }
        source = identity("accepted-execution-v1", contract)
        facts = Basis(
            strategy=strategy,
            result=contract["result_id"],
            engine=str(contract["engine_version"]),
            asset=asset,
            timeframe=contract["timeframe"],
            source=source,
            binding_verified=all(
                status.get(k) == "pass"
                for k in ("execution_verified", "engine_fresh", "backtest_trades")
            ),
            accepted_pace=None if pace is None else str(pace),
            coverage=None if coverage is None else str(coverage),
            paper_coverage=None
            if moves.get("coverage") is None
            else str(moves["coverage"]),
            paper_trades=moves["trades"],
            multiple=str(minimum),
            alternative=alternative,
            checks=status,
            reasons=reasons,
            robustness_required=robustness_required,
            digest=identity(
                source, status, reasons, pace, coverage, moves, minimum, alternative
            ),
        )
        return facts.model_dump(mode="json")
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return None


def contract_controls(raw: dict[str, Any]) -> dict[str, Any]:
    """Resolve only recorded kernel inputs. Never modify the signed raw binding.

    Older v2 confirmations store the selected profile in params and explicitly
    store a null override. Without a profile the shared kernel selected its
    versioned ATR default. A malformed override is never a default profile.
    """
    from forven.engine_provenance import BACKTEST_ENGINE_VERSION
    from forven.strategies import sizing
    from forven.strategies.execution_contract import parameter_identity

    controls = raw.get("execution_controls")
    if controls is None:
        params = raw.get("params")
        if (
            "execution_controls" not in raw
            or raw.get("execution_model") != "shared_kernel"
            or raw.get("version") != 2
            or raw.get("engine_version") != BACKTEST_ENGINE_VERSION
            or not isinstance(params, dict)
            or not raw.get("runtime_type")
            or not raw.get("execution_identity")
            or raw.get("paper_only")
            or not raw.get("result_id")
            or parameter_identity(raw["runtime_type"], params) != raw.get("params_hash")
        ):
            raise Conflict("promotion_binding_changed")
        if "execution_profile" not in params:
            return sizing.default_controls()
        controls = sizing.extract_execution_profile(params)
    if not isinstance(controls, dict) or not controls:
        raise Conflict("sizing_contract_changed")
    values = sizing.normalize_execution_controls(controls)
    if (not values or controls.get("sizing_mode") != values["sizing_mode"]
            or values["sizing_mode"] not in ("atr", "fraction", "kelly", "fixed", "full")):
        raise Conflict("sizing_contract_changed")
    # A forgiving UI parser must not silently replace a corrupt risk setting.
    for key in ("risk_per_trade", "atr_stop_multiplier", "kelly_lookback", "kelly_multiplier",
                "fixed_size", "stop_loss_pct", "take_profit_pct", "trailing_stop_pct", "time_stop_bars"):
        if controls.get(key) is not None and (
            type(controls[key]) is bool or values.get(key) is None
            or decimal(controls[key]) != decimal(values[key])
        ):
            raise Conflict("sizing_contract_changed")
    return values


def validate_profile(facts: Basis, raw: dict[str, Any], terms: Terms) -> None:
    """Verify the normalized sizing semantics of the exact accepted backtest."""
    profile = terms.contract
    if (
        not facts.binding_verified
        or identity("accepted-execution-v1", raw) != facts.source
        or profile.key != (facts.strategy, facts.result)
        or profile.legs != 1
        or not profile.position_rules
        or raw.get("paper_only")
    ):
        raise Conflict("promotion_binding_changed")
    values = contract_controls(raw)
    if (
        not values
        or profile.mode != values["sizing_mode"]
        or terms.tested_equity != decimal(raw.get("initial_capital"))
    ):
        raise Conflict("sizing_contract_changed")
    keys = {
        "fraction": ("risk_per_trade",),
        "fixed": ("fixed_size",),
        "atr": ("risk_per_trade", "atr_stop_multiplier"),
        "kelly": ("kelly_multiplier", "kelly_lookback"),
        "full": (),
    }
    if any(decimal(values.get(k)) != getattr(profile, k) for k in keys[profile.mode]):
        raise Conflict("sizing_contract_changed")


def validate_signal(raw: dict[str, Any], terms: Terms, signal: EntryIntent) -> None:
    """Bind price instructions to the accepted rules before any rounding or review.

    The source kernel expresses percentage exit distances in percentage points,
    and risk as a fraction. A close-at-next-bar rule and a moving trail cannot
    be certified by silently substituting an elapsed timer or a fixed stop.
    """
    from forven.strategies.sizing import DEFAULT_STOP_LOSS_PCT_FLOOR

    controls = contract_controls(raw)
    if not controls or raw.get("trade_mode") not in ("both", f"{signal.side}_only"):
        raise Conflict("signal_direction_unverified")
    if controls["trailing_stop_pct"] or controls["time_stop_bars"]:
        raise Conflict("exit_rule_unverified")
    if terms.partial_exits or (
        terms.contract.position_rules and terms.contract.position_rules.max_holding_ms
    ):
        raise Conflict("unbound_exit_rule")
    sign = 1 if signal.side == "long" else -1
    with localcontext() as ctx:
        ctx.prec = 96
        reference = terms.reference
        stop_pct = controls["stop_loss_pct"]
        if controls["sizing_mode"] == "atr":
            if signal.atr is not None:
                if signal.atr_ms is None or signal.atr_ms > signal.cutoff_ms:
                    raise Conflict("atr_unavailable")
                distance = signal.atr * decimal(controls["atr_stop_multiplier"])
            else:
                fallback = decimal(stop_pct or DEFAULT_STOP_LOSS_PCT_FLOOR) / 100
                if terms.atr_fallback != fallback:
                    raise Conflict("atr_fallback_changed")
                distance = reference * fallback
        elif stop_pct:
            distance = reference * decimal(stop_pct) / 100
        else:
            raise Conflict("stop_rule_unverified")
        if signal.stop != reference - sign * distance:
            raise Conflict("stop_rule_changed")
        target = controls["take_profit_pct"]
        expected = reference * (1 + sign * decimal(target) / 100) if target else None
        if signal.target != expected:
            raise Conflict("target_rule_changed")


class Assessment(Frozen):
    receipt: Key
    facts: Basis
    review_ms: Millis
    expires_ms: Millis
    report_version: Key | None
    holdout_id: Key | None
    prerequisites: paper.Prerequisites

    @property
    def key(self) -> str:
        return identity(self)

    def check(self, spec: paper.Tracking, now: int) -> None:
        if not self.review_ms <= now < self.expires_ms or not self.facts.matches(spec):
            raise Conflict("paper_evidence_stale")


def assess(
    batch: Batch, settings: Settings, intent: str, now: int, *, ttl_ms: int = 1000
) -> Assessment:
    """Private coordinator path, never deserialized from the API or cached status."""
    from forven import probation
    from forven.robustness import engine

    decision = next((d for d in admit(batch, settings) if d.intent == intent), None)
    terms = settings.requests.get(intent)
    signal = next((i for i in batch.intents if i.intent_id == intent), None)
    if (
        not decision
        or not terms
        or not signal
        or decision.status == "unknown"
        or not 0 < ttl_ms <= 1000
        or not batch.snapshot.as_of_ms <= now < decision.expires_ms
    ):
        raise Conflict("fresh_fit_required")
    strategy = decision.strategy
    report = probation.entry_check(
        strategy, submit_holdout=False, submit_holdout_when_clear=False
    )
    if not report.get("pool_basis"):
        raise Conflict("promotion_evidence_missing")
    facts = Basis.model_validate(report["pool_basis"])
    row = probation._strategy_row(strategy)
    if row is None or facts.asset != decision.asset or facts.strategy != strategy:
        raise Conflict("promotion_binding_changed")
    raw, error = probation._binding(row)
    if error:
        raise Conflict("promotion_binding_changed")
    validate_profile(facts, raw, terms)
    validate_signal(raw, terms, signal)
    if (
        signal.leverage != decimal(raw.get("leverage"))
        or signal.timeframe != facts.timeframe
        or signal.result_revision != facts.result
    ):
        raise Conflict("execution_profile_changed")
    # Read only. Disabled and exempt states are distinct from a recorded pass.
    held = engine.holdout_state(strategy, check_budget=False)
    verdict = held.get("state")
    sealed = {
        "missing": "missing",
        "exempt": "exempt",
        "running": "pending",
        "fail": "failed",
        "pass": "pass" if held.get("result_id") else "review",
    }.get(verdict, "review")
    checks = facts.checks
    required = {
        "execution_verified",
        "engine_fresh",
        "backtest_trades",
        "stage",
        "edge_covers_costs",
        "live_admission",
        "paper_confirmation",
        "paper_breakeven",
        "held_back",
    }
    if facts.robustness_required:
        required.add("robustness")
    # The candidate paper result is evaluated separately and cannot clear an
    # incumbent check. Holdout work always comes after cheaper prerequisites.
    downstream = {
        "paper_breakeven",
        "paper_confirmation",
        "held_back",
        "live_admission",
        "capacity",
        "execution_owner",
    }
    issues = [
        facts.reasons.get(k, k)
        for k in sorted(required | checks.keys())
        if checks.get(k) != "pass" and k not in downstream
    ]
    if facts.reasons.get("paper_breakeven") == "unresolved_paper_trades":
        issues.append("unresolved_paper_trades")
    if decision.fit.status == "normal_only" and decision.reasons != ("normal_only",):
        issues.append("trial_validation_missing")
    incumbent = bool(
        report.get("version")
        and required <= checks.keys()
        and all(x == "pass" for x in checks.values())
    )
    if incumbent and probation.admission_version(row) != report["version"]:
        raise Conflict("incumbent_evidence_changed")
    gate = paper.Prerequisites(
        blockers=tuple(dict.fromkeys(issues)),
        fit=decision.fit.status,
        backtest_coverage=facts.coverage,
        matching_cost_trades=facts.paper_trades,
        paper_coverage=facts.paper_coverage,
        min_cost_multiple=facts.multiple,
        min_paper_alternative=facts.alternative,
        current_policy_pass=incumbent,
        sealed=sealed,
    )
    return Assessment(
        receipt=identity(batch, settings, intent),
        facts=facts,
        review_ms=now,
        expires_ms=min(now + ttl_ms, decision.expires_ms),
        report_version=report.get("version"),
        holdout_id=held.get("result_id"),
        prerequisites=gate,
    )


def qualification(
    conn: sqlite3.Connection,
    writer: Writer,
    assessment: Assessment,
    binding: str,
    batch: Batch,
    settings: Settings,
    intent: str,
    now: int,
    *,
    commit: bool = False,
) -> paper.Review:
    """Scheduled paper review. Read-only calls can never consume a checkpoint."""
    spec = paper.tracking(conn, writer.account, binding)
    assessment.check(spec, now)
    terms = settings.requests.get(intent)
    signal = next((i for i in batch.intents if i.intent_id == intent), None)
    if (
        not terms
        or not signal
        or identity(terms.contract) != spec.contract
        or (
            signal.strategy_id,
            signal.result_revision,
            signal.family,
            signal.asset,
            signal.timeframe,
        )
        != (spec.strategy, spec.result, spec.family, spec.asset, spec.timeframe)
        or assessment.receipt != identity(batch, settings, intent)
    ):
        raise Conflict("tracking_binding_changed")
    return paper.review(
        conn, writer.account, binding, now, assessment.prerequisites, commit=commit
    )


def access(
    conn: sqlite3.Connection,
    writer: Writer,
    assessment: Assessment,
    binding: str,
    batch: Batch,
    settings: Settings,
    intent: str,
    rights: life.Access,
    now: int,
) -> life.Access:
    """Intersect current gates with an existing mandate, without creating one."""
    result = qualification(
        conn, writer, assessment, binding, batch, settings, intent, now
    )
    if (
        not result.qualified
        or not assessment.holdout_id
        or not assessment.report_version
        or rights.binding != binding
        or rights.scope != writer.account
        or rights.policy != identity(batch.policy, settings.limits)
        or not rights.effective_ms <= now < rights.expires_ms
        or rights.blockers
        or not rights.entry_allowed
    ):
        raise Conflict("entry_authority_missing")
    return rights.model_copy(
        update={
            "gate_revision": identity(rights.gate_revision, assessment.key),
            "expires_ms": min(rights.expires_ms, assessment.expires_ms),
        }
    )


def progress(
    conn: sqlite3.Connection, scope: str, entries: list[dict[str, Any]], at: int
) -> dict[str, dict[str, Any]]:
    """Use only matching, frozen clocks. Absence and ambiguity are not zero."""
    details = {}
    tracked: dict[str, list[paper.Tracking]] = {}
    for row in conn.execute("SELECT spec FROM pool_tracking WHERE scope=?", (scope,)):
        try:
            t = paper.Tracking.model_validate_json(row[0])
            tracked.setdefault(t.strategy, []).append(t)
        except ValueError:
            continue
    for e in entries:
        if not isinstance(e, dict) or not e.get("pool_basis"):
            continue
        try:
            facts = Basis.model_validate(e["pool_basis"])
            if e.get("strategy_id") != facts.strategy:
                continue
            matches = [t for t in tracked.get(facts.strategy, []) if facts.matches(t)]
            if len(matches) != 1:
                continue
            spec = matches[0]
            gate = paper.Prerequisites(
                blockers=(),
                fit="unknown",
                backtest_coverage=facts.coverage,
                matching_cost_trades=facts.paper_trades,
                paper_coverage=facts.paper_coverage,
                min_cost_multiple=facts.multiple,
                min_paper_alternative=facts.alternative,
                current_policy_pass=False,
                sealed="review",
            )
            out = paper.review(conn, scope, spec.key, at, gate, current_counts=True)
            details[facts.strategy] = {
                "observed_ms": out.elapsed_ms,
                "tracked_trips": out.trips,
                "monitoring_current": "monitoring_stale" not in out.blockers,
                "frozen_policy": spec.policy.version,
                "target_days": out.target.days if out.target else None,
                "target_trips": out.target.trips if out.target else None,
                "excluded": out.excluded,
                "checkpoint": out.checkpoint,
                "result": spec.result,
                "binding": spec.key,
            }
        except (ValueError, ArithmeticError):
            continue
    return details
