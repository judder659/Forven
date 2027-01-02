"""Prospective monitoring and bounded reviews. All policy experiments are shadow only."""

from __future__ import annotations

import sqlite3
from collections import Counter, defaultdict
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import Field, StrictBool, StrictInt, model_validator

from forven.portfolio.ledger import Conflict
from forven.portfolio.models import (
    Amount,
    Frozen,
    Key,
    Millis,
    Number,
    Positive,
    encode,
    identity,
)
from forven.portfolio.ownership import transaction
from forven.portfolio.sizing import ZERO
from forven.probation_rules import band_floor

DAY = 86_400_000
Count = Annotated[StrictInt, Field(ge=1, le=1000)]
Speed = Literal["fast", "regular", "slow"]


class Target(Frozen):
    trips: Count
    days: Count


class PaperPolicy(Frozen):
    version: Key
    fast: Target
    regular: Target
    slow: Target
    required_cycles: Annotated[StrictInt, Field(ge=1, le=5)] = 1
    cost_multiple: Positive = Decimal(2)
    alternative_min: Count = 10

    @classmethod
    def preset(
        cls, name: Literal["balanced", "faster", "stricter"] = "balanced"
    ) -> PaperPolicy:
        matrix = {
            "balanced": ((5, 3), (3, 7), (1, 14)),
            "faster": ((3, 2), (2, 5), (1, 7)),
            "stricter": ((8, 7), (5, 14), (2, 21)),
        }
        if name not in matrix:
            raise ValueError("unknown_preset")
        return cls(
            version=name,
            **{
                speed: Target(trips=n, days=d)
                for speed, (n, d) in zip(
                    ("fast", "regular", "slow"), matrix[name], strict=True
                )
            },
        )

    def target(self, pace: Decimal | None) -> Target | None:
        if pace is None or pace <= 0:
            return None
        return self.fast if pace >= 12 else self.regular if pace >= 3 else self.slow


class Tracking(Frozen):
    strategy: Key
    result: Key
    source: Key
    engine: Key
    asset: Key
    timeframe: Key
    contract: Key
    family: Key
    pace: Amount | None
    bound_ms: Millis
    started_ms: Millis
    promotion_evidence: StrictBool
    policy: PaperPolicy

    @property
    def start(self) -> int:
        return max(self.bound_ms, self.started_ms)

    @property
    def key(self) -> str:
        # Neither a restart, policy edit nor a later activation provides a new draw.
        return identity(
            self.strategy,
            self.result,
            self.source,
            self.engine,
            self.asset,
            self.timeframe,
            self.contract,
        )


class Sample(Frozen):
    event_id: Key
    at_ms: Millis
    kind: Literal[
        "coverage",
        "outage",
        "signal",
        "refused",
        "missed",
        "divergent",
        "partial",
        "settled",
        "no_fill",
    ]
    start_ms: Millis | None = None
    cycle: Key | None = None
    reference: Key | None = None
    market: Key | None = None
    forced: StrictBool = False
    # Affirmative proof is required for every completed, matched cycle.
    flat: StrictBool = False
    reconciled: StrictBool = False
    costs_complete: StrictBool = False
    net_equity_return: Number | None = None
    net_margin_return: Number | None = None

    @model_validator(mode="after")
    def coherent(self) -> Sample:
        if self.kind in ("coverage", "outage"):
            if self.start_ms is None or self.start_ms >= self.at_ms or self.cycle:
                raise ValueError("invalid_interval")
        elif not self.cycle or self.start_ms is not None:
            raise ValueError("cycle_identity_required")
        return self


def register(conn: sqlite3.Connection, scope: str, spec: Tracking) -> str:
    transaction(conn)
    inserted = conn.execute(
        "INSERT INTO pool_tracking VALUES(?,?,?) ON CONFLICT DO NOTHING",
        (scope, spec.key, encode(spec)),
    )
    if not inserted.rowcount and spec != tracking(conn, scope, spec.key):
        raise Conflict("tracking_frozen")
    return spec.key


def tracking(conn: sqlite3.Connection, scope: str, binding: str) -> Tracking:
    row = conn.execute(
        "SELECT spec FROM pool_tracking WHERE scope=? AND binding=?", (scope, binding)
    ).fetchone()
    if not row:
        raise Conflict("tracking_missing")
    spec = Tracking.model_validate_json(row[0])
    if spec.key != binding:
        raise Conflict("tracking_corrupt")
    return spec


def record(
    conn: sqlite3.Connection, scope: str, binding: str, item: Sample, now: int
) -> bool:
    transaction(conn)
    if item.at_ms > now:
        raise Conflict("future_paper_event")
    tracking(conn, scope, binding)
    params = (scope, binding, item.event_id)
    row = conn.execute(
        "SELECT payload FROM pool_samples WHERE scope=? AND binding=? AND event_id=?",
        params,
    ).fetchone()
    if row:
        if row[0] != encode(item):
            raise Conflict("paper_event_changed")
        return False
    conn.execute(
        "INSERT INTO pool_samples VALUES(?,?,?,?,?)",
        (*params, item.at_ms, encode(item)),
    )
    return True


def _intervals(events: list[Sample], start: int) -> list[tuple[int, int]]:
    """Sweep verified intervals, excluding the union of known outages."""
    changes: Counter[tuple[int, str]] = Counter()
    for item in events:
        if item.start_ms is not None and item.at_ms > start:
            changes[max(start, item.start_ms), item.kind] += 1
            changes[item.at_ms, item.kind] -= 1
    counts: Counter[str] = Counter()
    intervals: list[tuple[int, int]] = []
    last = start
    for (at, kind), delta in sorted(changes.items()):
        if at > last and counts["coverage"] > 0 and not counts["outage"]:
            if intervals and last == intervals[-1][1]:
                intervals[-1] = intervals[-1][0], at
            else:
                intervals.append((last, at))
        counts[kind] += delta
        last = at
    return intervals


class Prerequisites(Frozen):
    """Computed by the existing gate evaluator, never supplied by an HTTP caller."""

    # A positive paper result is scored separately. These are all cheaper checks.
    blockers: tuple[Key, ...]
    fit: Literal["unknown", "trial", "neither", "normal_only"]
    backtest_coverage: Number | None
    matching_cost_trades: Annotated[StrictInt, Field(ge=0)]
    paper_coverage: Number | None
    min_cost_multiple: Amount
    min_paper_alternative: Annotated[StrictInt, Field(ge=0, le=1000)]
    current_policy_pass: StrictBool
    sealed: Literal["pass", "failed", "missing", "pending", "review", "exempt"]
    margin_history: tuple[Number, ...] = ()


class Review(Frozen):
    status: Literal["waiting", "failed", "parked", "passed"]
    binding: Key
    policy: Key
    as_of_ms: Millis
    target: Target | None
    elapsed_ms: Millis
    trips: int
    checkpoint: int | None
    skipped: tuple[int, ...] = ()
    next_checkpoint: int | None = None
    prefix: Key | None = None
    signals: int
    refused: int
    no_fills: int
    excluded: dict[str, int]
    blockers: tuple[Key, ...]
    downstream: tuple[Key, ...]
    net: Number | None = None
    band: Number | None = None
    shadow_in_band: StrictBool | None = None

    @property
    def qualified(self) -> bool:
        return self.status == "passed" and not self.blockers and not self.downstream


def _exclusion(
    group: list[Sample], spec: Tracking, spans: list[tuple[int, int]]
) -> str | None:
    opens = [e for e in group if e.kind == "signal"]
    ends = [e for e in group if e.kind in ("settled", "refused", "no_fill")]
    if any(e.kind in ("missed", "divergent") for e in group):
        return "decision_mismatch"
    if len(opens) != 1 or len(ends) > 1:
        return "ambiguous_cycle"
    if opens[0].at_ms < spec.start:
        return "pre_binding"
    if any(e.reference != spec.key or e.market != spec.asset for e in group):
        return "wrong_binding"
    if any(e.forced for e in group):
        return "forced"
    if not ends:
        return "incomplete"
    end = ends[0]
    if any(e.at_ms < opens[0].at_ms or e.at_ms > end.at_ms for e in group):
        return "invalid_sequence"
    if not any(a <= opens[0].at_ms <= end.at_ms <= b for a, b in spans):
        return "monitoring_gap"
    if end.kind != "settled":
        return (
            "partial_unsettled" if any(e.kind == "partial" for e in group) else end.kind
        )
    if not end.flat or not end.reconciled:
        return "unresolved"
    if (
        not end.costs_complete
        or end.net_equity_return is None
        or end.net_margin_return is None
    ):
        return "missing_costs"
    return None


def review(
    conn: sqlite3.Connection,
    scope: str,
    binding: str,
    now: int,
    gate: Prerequisites,
    *,
    commit: bool = False,
    current_counts: bool = False,
) -> Review:
    """Inspect without writes by default. A score requires an existing write transaction."""
    if commit:
        transaction(conn)
    spec = tracking(conn, scope, binding)
    policy = spec.policy
    target = policy.target(spec.pace)
    events = [
        Sample.model_validate_json(r[0])
        for r in conn.execute(
            """SELECT payload FROM pool_samples WHERE scope=? AND binding=? AND at_ms<=?
           ORDER BY at_ms,event_id""",
            (scope, binding, now),
        )
    ]
    spans = _intervals(events, spec.start)
    elapsed = sum(b - a for a, b in spans)
    groups: dict[str, list[Sample]] = defaultdict(list)
    for e in events:
        if e.cycle:
            groups[e.cycle].append(e)
    finished = []
    excluded: Counter[str] = Counter()
    for group in groups.values():
        issue = _exclusion(group, spec, spans)
        if issue:
            excluded[issue] += 1
        else:
            finished.append(next(e for e in group if e.kind == "settled"))
    finished.sort(key=lambda e: (e.at_ms, e.event_id))
    count = len(finished)
    blockers = list(gate.blockers)
    if not spec.promotion_evidence:
        blockers.append("paper_only")
    if not target:
        blockers.append("pace_unknown")
    if gate.fit not in ("trial", "normal_only"):
        blockers.append("fit_" + gate.fit)
    if target and elapsed < target.days * DAY:
        blockers.append("monitoring_days")
    if not spans or spans[-1][1] < now:
        blockers.append("monitoring_stale")
    blockers.extend(
        k
        for k in sorted(excluded)
        if k not in {"no_fill", "refused", "pre_binding", "wrong_binding", "forced"}
    )
    multiple = max(policy.cost_multiple, gate.min_cost_multiple)
    if not (
        (gate.backtest_coverage is not None and gate.backtest_coverage >= multiple)
        or (
            gate.min_paper_alternative > 0
            and gate.matching_cost_trades
            >= max(gate.min_paper_alternative, policy.alternative_min)
            and gate.matching_cost_trades <= count
            and gate.paper_coverage is not None
            and gate.paper_coverage >= multiple
        )
    ):
        blockers.append(
            "cost_unknown" if gate.backtest_coverage is None else "cost_coverage"
        )
    downstream = []
    if not gate.current_policy_pass:
        downstream.append("incumbent_gates")
    if gate.sealed != "pass":
        downstream.append("held_back_" + gate.sealed)
    prior = conn.execute(
        """SELECT result FROM pool_reviews WHERE scope=? AND binding=?
                           ORDER BY checkpoint DESC LIMIT 1""",
        (scope, binding),
    ).fetchone()
    last = Review.model_validate_json(prior[0]) if prior else None
    old = (last.checkpoint or 0) if last else 0
    if last:
        if (
            last.binding != binding
            or last.policy != identity(policy)
            or now < last.as_of_ms
        ):
            raise Conflict("paper_review_changed")
        if count < last.trips or last.prefix != identity(finished[: last.trips]):
            blockers.append("scored_prefix_changed")
        if last.status in ("passed", "parked"):
            # Scored prefixes are immutable. A dashboard can explicitly ask for
            # current monitoring counts, which cannot be submitted as a review.
            if not current_counts:
                return last.model_copy(
                    update={
                        "blockers": tuple(dict.fromkeys(blockers)),
                        "downstream": tuple(downstream),
                    }
                )
            if commit:
                raise Conflict("monitoring_is_read_only")
    possible = [
        m * target.trips for m in (1, 2, 4) if target and m * target.trips > old
    ]
    reached = [n for n in possible if n <= count]
    if current_counts and commit:
        raise Conflict("monitoring_is_read_only")
    if not reached or last and last.trips >= count:
        blockers.append("more_round_trips")
    out = Review(
        status="waiting",
        binding=binding,
        policy=identity(policy),
        as_of_ms=now,
        target=target,
        elapsed_ms=elapsed,
        trips=count,
        checkpoint=None,
        signals=sum(e.kind == "signal" for e in events),
        refused=excluded["refused"],
        no_fills=excluded["no_fill"],
        excluded=dict(excluded),
        next_checkpoint=possible[0] if possible else None,
        blockers=tuple(dict.fromkeys(blockers)),
        downstream=tuple(downstream),
    )
    if current_counts:
        return out.model_copy(update={"checkpoint": last.checkpoint if last else None})
    if out.blockers or not commit:
        return out
    checkpoint = reached[-1]
    compounded = Decimal(1)
    for item in finished:
        compounded *= max(ZERO, 1 + item.net_equity_return)
    net = compounded - 1
    margin = sum((e.net_margin_return for e in finished), ZERO)
    floor = band_floor([float(n) for n in gate.margin_history], count, 5)
    band = Decimal(str(floor)) if floor is not None else None
    status = (
        "passed" if net > ZERO else "parked" if checkpoint == possible[-1] else "failed"
    )
    out = out.model_copy(
        update={
            "status": status,
            "net": net,
            "band": band,
            "shadow_in_band": None if band is None else margin >= band,
            "checkpoint": checkpoint,
            "skipped": tuple(reached[:-1]),
            "prefix": identity(finished),
            "next_checkpoint": next((n for n in possible if n > checkpoint), None)
            if status == "failed"
            else None,
        }
    )
    conn.execute(
        "INSERT INTO pool_reviews VALUES(?,?,?,?,?)",
        (scope, binding, checkpoint, now, encode(out)),
    )
    return out
