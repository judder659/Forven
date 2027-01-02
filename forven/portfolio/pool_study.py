"""Shared-pool arm of the existing paired simulator. No account authority."""

from __future__ import annotations

from collections import Counter
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import Field, StrictBool, StrictInt, model_validator

from forven.live_pool import admit
from forven.portfolio.models import (
    Batch,
    Fraction,
    Frozen,
    Key,
    Millis,
    Positive,
    identity,
)
from forven.portfolio.pool_models import Limits, Preference, Route, Settings, Terms
from forven.portfolio.profiles import Contract
from forven.portfolio.sizing import fmt
from forven.portfolio.snapshot import issues

CHUNK = 2000
MAX_SCANS = 32 * CHUNK


class Template(Frozen):
    strategy: Key
    result: Key
    asset: Key
    # Includes parameters, calendar, signal timing, data versions, cost and exit rules.
    fingerprint: Key
    known_ms: Millis
    tiers: tuple[Fraction, ...]
    stage: Literal["select", "trial", "normal"]
    pinned: Fraction | None = None
    compatible_leverages: tuple[Positive, ...] = ()
    tested_equity: Positive | None = None
    exit_low: Positive | None = None
    atr_fallback: Fraction | None = None
    units_cap: Positive | None = None
    risk_cap_usd: Positive | None = None

    @property
    def key(self) -> tuple[str, str]:
        return self.strategy, self.result

    def terms(self, contract: Contract, ref: Decimal) -> Terms:
        if (
            contract.key != self.key
            or contract.legs != 1
            or not contract.position_rules
        ):
            raise ValueError("unsupported_trigger_contract")
        return Terms(
            contract=contract,
            reference=ref,
            **self.model_dump(
                exclude={"strategy", "result", "asset", "fingerprint", "known_ms"}
            ),
        )


class SignalFact(Frozen):
    intent: Key
    available_ms: Millis
    reference: Positive
    fingerprint: Key
    # Old observations can remain descriptive. Missing clocks block a release.
    protected_ms: Millis | None = None
    ambiguous: StrictBool = False


class Study(Frozen):
    revision: Key
    limits: Limits
    routes: tuple[Route, ...]
    templates: tuple[Template, ...]
    min_families: Annotated[StrictInt, Field(ge=1, le=500)]
    protection_ms: Annotated[StrictInt, Field(gt=0, le=10_000)]
    cash_comparison: StrictBool
    minimum_balance: Positive
    maximum_balance: Positive
    cohort: Key
    source_manifest: Key
    reservation: Preference | None = None

    # Future data collection remains separate from replay and policy publication.
    @model_validator(mode="after")
    def supported(self) -> Study:
        if (
            not self.templates
            or not self.routes
            or self.minimum_balance > self.maximum_balance
            or len({r.asset for r in self.routes}) != len(self.routes)
            or len({t.key for t in self.templates}) != len(self.templates)
            or any(
                t.asset not in {r.asset for r in self.routes} for t in self.templates
            )
        ):
            raise ValueError("invalid_pool_design")
        return self

    def validate_plan(
        self, profiles: tuple[Contract, ...], standards: Any, equity: Decimal
    ) -> None:
        if (
            standards.primary != "pool"
            or standards.benchmark != "strict"
            or self.cash_comparison
            and standards.comparisons < 2
            or not self.minimum_balance <= equity <= self.maximum_balance
        ):
            raise ValueError("pool_comparison_scope")
        r = self.reservation
        if (
            r
            and r.cap_usd
            and (
                r.cap_usd > self.minimum_balance * self.limits.total
                or not any(
                    r.applies(t.strategy, t.result, t.asset) for t in self.templates
                )
                or any(item.at_ms >= standards.declared_ms for item in r.pressure)
                or not standards.evaluation_ms
                <= r.starts_ms
                < r.expires_ms
                <= standards.end_ms
                or standards.comparisons < 2 + int(self.cash_comparison)
            )
        ):
            raise ValueError("reservation_scope")
        contracts = {p.key: p for p in profiles}
        if {t.key for t in self.templates} != set(contracts):
            raise ValueError("pool_roster_changed")
        for t in self.templates:
            if t.known_ms > standards.declared_ms:
                raise ValueError("future_pool_terms")
            t.terms(contracts[t.key], Decimal(1))


def settings(
    study: Study,
    batch: Batch,
    observations: tuple[SignalFact, ...],
    profiles: dict[tuple[str, str], Contract],
    history: dict[tuple[str, str], list[Decimal]],
    pinned: dict[tuple[str, str], Decimal],
    *,
    history_at: dict[tuple[str, str], list[int]] | None = None,
    history_gaps: set[tuple[str, str]] | None = None,
) -> Settings:
    templates = {t.key: t for t in study.templates}
    facts = {item.intent: item for item in observations}
    requests = {}
    for i in batch.intents:
        key = i.strategy_id, i.result_revision
        t = templates.get(key)
        fact = facts.get(i.intent_id)
        if (
            not t
            or not fact
            or t.asset != i.asset
            or t.fingerprint != fact.fingerprint
            or fact.available_ms > i.known_ms
            or fact.ambiguous
            or key not in profiles
        ):
            continue
        terms = t.terms(profiles[key], fact.reference)
        if terms.contract.mode == "kelly":
            if not history_at or key in (history_gaps or ()) or key not in history_at:
                continue
            returns = tuple(
                value
                for at, value in zip(history_at[key], history[key], strict=True)
                if at <= i.cutoff_ms
            )
            terms = terms.model_copy(update={"closes": returns})
        if key in pinned:
            terms = terms.model_copy(update={"stage": "trial", "pinned": pinned[key]})
        requests[i.intent_id] = terms
    return Settings(limits=study.limits, routes=study.routes, requests=requests)


def evaluations(
    batch: Batch, config: Settings, *, preference: Preference | None = None
) -> dict:
    """Translate exact decisions into the common audit format without a second allocator."""
    intents = {i.intent_id: i for i in batch.intents}
    rows = []
    problems = list(issues(batch))
    for d in admit(batch, config, preference=preference):
        i = intents[d.intent]
        size = d.fit.selected
        proposed = d.status == "accepted"
        if d.status == "unknown" and not i.gate:
            problems.extend(d.reasons)
        outcome = (
            "proposed"
            if proposed
            else "held"
            if i.gate or d.status == "unknown"
            else "skipped"
        )
        rows.append(
            {
                "batch_id": batch.batch_id,
                "snapshot_id": d.snapshot,
                "intent_id": d.intent,
                "mode": batch.mode,
                "policy_revision": batch.policy.revision,
                "decision_id": identity(batch.batch_id, d.key),
                "receipt_id": d.key,
                "strategy_id": d.strategy,
                "asset": d.asset,
                "side": d.side,
                "source": d.source,
                "stage": i.stage,
                "family": i.family,
                "outcome": outcome,
                "reasons": list(d.reasons),
                "rank": d.rank,
                "competitor_ids": list(d.competitors),
                "expires_ms": d.expires_ms,
                "approved_units": fmt(size.units) if proposed else "0",
                "worst_price": fmt(size.limit) if size else None,
                "rounded_stop": fmt(size.stop) if size else None,
                "rounded_target": fmt(size.target) if size and size.target else None,
                "risk_usd": fmt(size.forward) if proposed else "0",
                "tier": fmt(size.tier) if size else None,
                "pool": d.model_dump(mode="json"),
            }
        )
    return {
        "batch_id": batch.batch_id,
        "snapshot_id": batch.snapshot.snapshot_id,
        "scope": batch.snapshot.scope.key,
        "mode": batch.mode,
        "run_id": batch.run_id,
        "revision": batch.policy.revision,
        "as_of_ms": batch.snapshot.as_of_ms,
        "complete": not problems,
        "expected": len(batch.expected),
        "received": len(batch.members),
        "inputs": batch.model_dump(mode="json"),
        "summary": {
            "reasons": list(dict.fromkeys(problems)),
            "counts": dict(Counter(r["outcome"] for r in rows)),
            "scope": batch.snapshot.scope.model_dump(mode="json"),
            "terms_digest": identity(config),
        },
        "decisions": rows,
    }
