"""No-effect pool comparisons. Only immutable evidence enters the observer."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterator

from pydantic import StrictBool

from forven.live_pool import admit
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import Batch, Frozen, Key, Millis, encode
from forven.portfolio.pool_models import Decision, Settings
from forven.portfolio.snapshot import issues


class Comparison(Frozen):
    batch_id: Key
    scope: Key
    as_of_ms: Millis
    revision: Key
    decisions: tuple[Decision, ...]
    incumbent: dict[Key, Key]
    complete: StrictBool
    gaps: tuple[Key, ...]
    # Authority is deliberately absent. The projection contains no executable token.


class Input(Frozen):
    batch: Batch
    settings: Settings
    # Stable observed scanner key -> strategy intent ID.
    links: dict[Key, Key]


_supplied: ContextVar[Input | None] = ContextVar(
    "approved_pool_observation", default=None
)


@contextmanager
def observed(inputs: Input) -> Iterator[None]:
    """Bind only a frozen point-in-time observation. No callbacks into the venue."""
    token = _supplied.set(Input.model_validate(inputs))
    try:
        yield
    finally:
        _supplied.reset(token)


def compare(
    scope: str,
    batch_id: str,
    at: int,
    complete: bool,
    candidates: list[dict],
    expected: tuple[str, ...],
    *,
    frozen: Input | None = None,
) -> Comparison:
    gaps = [] if complete else ["batch_incomplete"]
    frozen = frozen or _supplied.get()
    decisions = ()
    revision = "unknown"
    baseline = {}
    if frozen is None:
        gaps.append("pool_inputs_missing")
    else:
        b = frozen.batch
        s = b.snapshot
        revision = frozen.settings.limits.revision
        view = s.scope.model_copy(update={"book": "all"})
        by_id = {i.intent_id: i for i in b.intents}
        if (
            scope != view.key
            or b.mode != "shadow"
            or b.expected != tuple(sorted(expected))
            or s.as_of_ms != at
            or s.scope.book != "main"
        ):
            gaps.append("scope_or_snapshot_changed")
        if (
            len(frozen.links) != len(by_id)
            or set(frozen.links.values()) != set(by_id)
            or len(candidates) != len(by_id)
        ):
            gaps.append("signal_coverage")
        for c in candidates:
            i = by_id.get(frozen.links.get(c.get("intent_id")))
            if (
                not i
                or i.intent_id in baseline
                or (
                    c.get("strategy_id"),
                    c.get("result_revision"),
                    c.get("asset"),
                    c.get("side"),
                    c.get("timeframe"),
                )
                != (i.strategy_id, i.result_revision, i.asset, i.side, i.timeframe)
                or c.get("bar_ms") != i.bar_ms
            ):
                gaps.append("signal_changed")
                continue
            outcome = c.get("outcome")
            if outcome not in (
                "held",
                "skipped",
                "filled",
                "submitted",
                "refused",
                "proposed",
            ):
                gaps.append("incumbent_unresolved")
                outcome = "unknown"
            baseline[i.intent_id] = outcome
        gaps.extend(issues(b))
        if not gaps:
            decisions = admit(b, frozen.settings)
            if any(d.status == "unknown" for d in decisions):
                gaps.append("pool_inputs_unverified")
    return Comparison(
        batch_id=batch_id,
        scope=scope,
        as_of_ms=at,
        revision=revision,
        decisions=decisions,
        incumbent=baseline,
        complete=not gaps,
        gaps=tuple(dict.fromkeys(gaps)),
    )


def persist(conn: sqlite3.Connection, record: Comparison) -> None:
    if not conn.in_transaction:
        raise Conflict("observation_writer_required")
    data = encode(record)
    inserted = conn.execute(
        """INSERT INTO pool_observations VALUES(?,?,?,?,?,?)
                          ON CONFLICT DO NOTHING""",
        (
            record.scope,
            record.batch_id,
            record.as_of_ms,
            record.revision,
            int(record.complete),
            data,
        ),
    )
    if not inserted.rowcount:
        row = conn.execute(
            "SELECT payload FROM pool_observations WHERE scope=? AND batch_id=?",
            (record.scope, record.batch_id),
        ).fetchone()
        if not row or row[0] != data:
            raise Conflict("comparison_changed")


def summarize(records: list[Comparison]) -> dict[str, Any]:
    from collections import Counter

    gaps = Counter(gap for r in records for gap in r.gaps)
    results = Counter(d.status for r in records if r.complete for d in r.decisions)
    causes = Counter(
        (d.reasons[0] if d.reasons else d.status)
        for r in records
        if r.complete
        for d in r.decisions
    )
    return {
        "scans": len(records),
        "complete": sum(r.complete for r in records),
        "decisions": dict(results),
        "reasons": dict(causes),
        "gaps": dict(gaps),
        "distinct": len({d.intent for r in records if r.complete for d in r.decisions}),
        "activation_allowed": False,
    }
