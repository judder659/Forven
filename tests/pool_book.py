"""End-to-end, synthetic approval chain. No test bypass of a lifecycle stage."""

from __future__ import annotations

import sqlite3
from decimal import Decimal as D
from pathlib import Path

from forven.portfolio.examples import T
from forven.portfolio.models import Batch, identity
from forven.portfolio.ownership import Account, Writer, provision
from forven.portfolio.pool_lifecycle import Access, enroll
from forven.portfolio.pool_models import Settings
from forven.portfolio.pool_paper import (
    DAY,
    PaperPolicy,
    Prerequisites,
    Sample,
    Tracking,
    record,
    register,
    review,
)
from forven.portfolio.schema import install


def book(
    batch: Batch,
    settings: Settings,
    path: Path | str = ":memory:",
    *,
    cycles: int = 1,
    baseline: D = D(50),
    enroll_now: bool = True,
) -> tuple[sqlite3.Connection, Writer, dict[str, Access]]:
    c = sqlite3.connect(path)
    install(c)
    c.execute("PRAGMA foreign_keys=ON")
    c.execute("BEGIN IMMEDIATE")
    account = Account(network="simulation", owner=batch.snapshot.scope.wallet)
    revision = identity(batch.policy, settings.limits)
    now = T - 500
    writer = provision(c, account, revision, T - 65_000, T + DAY)
    decisions = {}
    for signal in batch.intents:
        t = settings.requests[signal.intent_id]
        spec = Tracking(
            strategy=signal.strategy_id,
            result=signal.result_revision,
            source="source",
            engine="v1",
            asset=signal.asset,
            timeframe=signal.timeframe,
            family=signal.family,
            contract=identity(t.contract),
            pace="1",
            bound_ms=t.contract.known_ms,
            started_ms=T - 16 * DAY,
            promotion_evidence=True,
            policy=PaperPolicy.preset().model_copy(update={"required_cycles": cycles}),
        )
        binding = register(c, writer.account, spec)
        for e in [
            Sample(event_id="a", kind="coverage", start_ms=spec.start, at_ms=now),
            Sample(
                event_id="b",
                kind="signal",
                cycle="x",
                at_ms=now - 200,
                reference=binding,
                market=spec.asset,
            ),
            Sample(
                event_id="c",
                kind="settled",
                cycle="x",
                at_ms=now - 100,
                reference=binding,
                market=spec.asset,
                flat=True,
                reconciled=True,
                costs_complete=True,
                net_equity_return=".01",
                net_margin_return=".02",
            ),
        ]:
            record(c, writer.account, binding, e, now)
        gate = Prerequisites(
            blockers=(),
            fit="trial",
            backtest_coverage="2",
            matching_cost_trades=0,
            paper_coverage=None,
            min_cost_multiple=2,
            min_paper_alternative=10,
            current_policy_pass=True,
            sealed="pass",
        )
        assert review(c, writer.account, binding, now, gate, commit=True).qualified
        access = Access(
            scope=writer.account,
            binding=binding,
            policy=revision,
            mandate="permit",
            effective_ms=now,
            expires_ms=T + DAY,
            gate_revision="validated",
            blockers=(),
            entry_allowed=True,
            authorized_tiers=t.tiers,
            normal_allowed=True,
            graduation_allowed=True,
            demotion_allowed=False,
        )
        if enroll_now:
            enroll(c, writer, access, gate, baseline, now)
        decisions[signal.strategy_id] = access
    return c, writer, decisions
