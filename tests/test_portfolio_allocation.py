from __future__ import annotations

import random
import sqlite3
from decimal import Decimal as D
from itertools import permutations

import pytest
from pydantic import ValidationError

from forven.db import get_db, get_db_immediate
from forven.portfolio import ledger, policy as rules, schema, snapshot
from forven.portfolio.allocation import allocate
from forven.portfolio.models import (
    Batch,
    Exposure,
    Member,
    Pool,
    Scope,
    VenuePosition,
    encode,
)
from forven.portfolio.scenarios import measure, signed_extremes
from forven.portfolio.sizing import floor_lots, minimum_units
from tests.portfolio_fixtures import T, account, batch, intent, policy


def test_acceptance_examples_and_all_orderings() -> None:
    sealed = batch()
    expected = allocate(sealed)
    by_name = {d.strategy_id: d for d in expected}
    near = by_name["A17"]
    assert near.rounded_units == D("3.5") and near.loss_per_unit == D(".224")
    assert near.minimum_units == D("5.2") and near.minimum_risk_usd == D("1.1648")
    assert near.stage_risk_usd == D(".8") and near.reasons[0] == "below_minimum"
    assert near.approved_units == near.risk_usd == 0
    a, b = by_name["A23"], by_name["A31"]
    assert a.minimum_units == b.minimum_units == 103 and a.minimum_risk_usd == D(
        ".7416"
    )
    assert a.approved_units == 125 and a.signed_delta == -125 and a.risk_usd == D(".9")
    assert b.reasons == ("ranked_out", "asset:DOGE") and b.competitor_ids == (
        a.intent_id,
    )
    eth = by_name["B04"]
    assert eth.approved_units == D(".020") and eth.margin_usd == D("40.80")
    assert sum(d.risk_usd for d in expected) == D("2.78")
    for ordering in permutations(sealed.intents):
        candidate = batch(*ordering, *ordering, members=tuple(reversed(sealed.members)))
        assert encode(allocate(candidate)) == encode(expected)
    assert Batch.model_validate_json(encode(sealed)) == sealed


def test_incremental_mark_risk_and_pending_are_charged_once() -> None:
    opened = Exposure(
        key="e",
        asset="ETH",
        side="long",
        strategy_id="S",
        family="test",
        cluster="eth",
        stage="probation",
        units=".1",
        entry="2050",
        stop="1930",
        margin_usd="205",
        remaining_cost_usd=1,
        protected=True,
        trade_id="t",
    )
    pending = Exposure(
        **{
            **opened.model_dump(),
            "key": "p",
            "kind": "pending",
            "units": ".01",
            "remaining_cost_usd": ".1",
            "reservation_id": "r",
            "reserved_risk_usd": "2",
        }
    )
    s = account(
        equity_usd=985,
        drawdown_floor_usd=960,
        exposures=(opened, pending),
        positions=(VenuePosition(asset="ETH", signed_units=".1"),),
    )
    book = measure(s, policy())
    assert book.open_usd == 13 and book.reserved_usd == 2 and book.forward_usd == 10
    assert book.headroom()["daily"] == 5 and book.headroom()["drawdown"] == 15
    assert not snapshot.issues(batch(snapshot=s))
    assert signed_extremes(D(90), (D(20), D(-20))) == (70, 110)


@pytest.mark.parametrize(
    "fault,reason",
    [
        ({"halted": True}, "trading_halted"),
        ({"exits_verified": False}, "protection_unknown"),
        ({"reconciled": False}, "reconciliation_pending"),
        ({"sources": ()}, "book_unavailable"),
        ({"free_slots": None}, "slot_status_unknown"),
        (
            {"positions": (VenuePosition(asset="DOGE", signed_units=1),)},
            "position_mismatch",
        ),
        ({"as_of_ms": T + 1500}, "stale_mark"),
        ({"as_of_ms": T - 100}, "clock_inconsistent"),
    ],
)
def test_unavailable_book_never_approves(fault: dict, reason: str) -> None:
    decisions = allocate(batch(snapshot=account(**fault)))
    assert all(
        d.outcome == "held" and d.risk_usd == 0 and reason in d.reasons
        for d in decisions
    )


def test_deadline_missing_reports_and_no_signal_are_distinct() -> None:
    item = intent("B04")
    for members in ((), (Member(strategy_id="B04", outcome="failed"),)):
        assert "batch_incomplete" in allocate(batch(item, members=members))[0].reasons
    assert "batch_expired" in allocate(batch(item, deadline_ms=T))[0].reasons
    no_signal = batch(
        expected=("EMPTY",),
        intents=(),
        members=(Member(strategy_id="EMPTY", outcome="no_signal"),),
    )
    assert not snapshot.issues(no_signal) and not allocate(no_signal)
    assert all(
        d.reasons == ("slot_full",)
        for d in allocate(batch(item, snapshot=account(free_slots=0)))
    )
    assert (
        "policy_missing"
        in allocate(batch(item, policy=policy(approval=None)))[0].reasons
    )
    assert (
        "correlation_unknown"
        in allocate(batch(item, policy=policy(gross_fallback=False)))[0].reasons
    )


def test_event_identity_survives_policy_revision_and_contract_change() -> None:
    first, revised = intent("B04"), intent("B04", result_revision="r2", full_units=".5")
    assert first.intent_id == revised.intent_id
    with pytest.raises(ValueError, match="conflicting_intent"):
        batch(first, revised)
    with pytest.raises(ValidationError):
        intent("B04", source="manual")
    with pytest.raises(ValidationError):
        Scope(network="mainnet", wallet="0x1234", profile="local", book="main")
    d = allocate(batch(intent("B04", source="manual", request_id="req")))[0]
    assert d.outcome == "held" and "manual_terms_changed" in d.reasons


def test_no_lookahead_and_verified_ranking_only() -> None:
    p = policy(ranking="evidence")
    a = intent(
        "A23", evidence_score=2, uncertainty=1, diversification=0, verified_costs=True
    )
    b = intent(
        "A31", evidence_score=3, uncertainty=1, diversification=0, verified_costs=True
    )
    assert allocate(batch(a, b, policy=p))[0].strategy_id == "A31"
    assert allocate(batch(intent("A23"), policy=p))[0].reasons == ("evidence_missing",)
    assert allocate(batch(intent("A23", cutoff_ms=T + 1)))[0].reasons == (
        "future_evidence",
    )
    assert allocate(batch(intent("A23", metadata_revision="new")))[0].reasons == (
        "contract_changed",
    )
    assert allocate(batch(a, policy=policy(effective_ms=T + 1)))[0].reasons == (
        "policy_changed",
    )


@pytest.mark.parametrize("kind", ["fixed", "atr", "kelly", "fraction", "full"])
def test_profile_reference_is_separate_from_wallet_and_venue_minimum(kind: str) -> None:
    reference, quantity = rules.profile_units(
        policy(),
        account(),
        controls={"sizing_mode": kind, "fixed_size": 150, "risk_per_trade": 0.01},
        price=D(100),
        leverage=D(1),
        stop_distance=D(".01"),
        closed_gross=(0.1, -0.05, 0.1),
        occupied_usd=D(100),
        legs=2,
    )
    assert reference == 200
    assert 0 <= quantity <= 1
    assert rules.capital_reference(policy(), D(400)) == 200
    assert rules.drawdown_scale(
        D(".6"),
        D(".1"),
        reduce_at=D(".08"),
        recover_below=D(".03"),
        floor=D(".5"),
        recovery_step=D(".05"),
        halted=False,
    ) == D(".5")


def test_overlapping_pools_and_rounding_property() -> None:
    rng = random.Random(92)
    for iteration in range(65):
        ceiling = D(rng.randrange(25, 1500)) / 100
        signals = tuple(
            intent(
                str(n),
                family="a" if n % 2 else "b",
                side="short",
                full_risk_usd=rng.randrange(1, 12),
                full_units=rng.randrange(100, 1500),
            )
            for n in range(rng.randrange(1, 13))
        )
        p = policy(
            total_usd=ceiling,
            pools=(Pool(dimension="family", value="b", limit_usd="1.70"),),
        )
        plan = allocate(batch(*signals, policy=p))
        assert sum(d.risk_usd for d in plan) <= ceiling
        assert sum(d.risk_usd for d in plan if d.family == "b") <= D("1.70")
        assert sum(d.margin_usd for d in plan) <= p.margin_usd
        for d in plan:
            assert d.risk_usd <= d.stage_risk_usd and d.approved_units <= d.stage_units
            assert not d.approved_units or d.approved_units * d.worst_price >= 10
            assert d.approved_units == int(d.approved_units)
        assert plan == allocate(batch(*reversed(signals), policy=p)), iteration
    assert minimum_units(D(10), D(2), D(".1")) == 5 and floor_lots(
        D("4.999"), D(".1")
    ) == D("4.9")


def test_schema_idempotency_evidence_restart_and_event_deduplication(
    forven_db: object,
) -> None:
    original = batch()
    with get_db_immediate() as conn:
        schema.install(conn)
        schema.install(conn)
        assert ledger.event(
            conn, "local", "fill-1", "fill", "order-1", T, T, {"qty": "1"}
        )
        assert not ledger.event(
            conn, "local", "fill-1", "fill", "order-1", T, T + 1, {"qty": "1"}
        )
        with pytest.raises(ledger.Conflict):
            ledger.event(conn, "local", "fill-1", "fill", "order-1", T, T, {"qty": "2"})
    assert ledger.persist(original, get_db_immediate) == ledger.persist(
        original, get_db_immediate
    )
    with get_db() as conn:
        restored = ledger.load(conn, original.batch_id)
        assert encode(allocate(restored)) == encode(allocate(original))
        assert (
            conn.execute("SELECT count(*) FROM portfolio_decisions").fetchone()[0] == 4
        )
        for table in (
            "trades",
            "portfolio_positions",
            "portfolio_reservations",
            "strategy_probation",
        ):
            assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    with pytest.raises(ledger.Conflict):
        ledger.persist(batch(policy=policy(total_usd=10)), get_db_immediate)


def test_schema_respects_caller_transaction() -> None:
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("SAVEPOINT upgrade")
        schema.install(conn)
        conn.execute("ROLLBACK TO upgrade")
        assert not conn.execute(
            "SELECT name FROM sqlite_master WHERE name LIKE 'portfolio_%'"
        ).fetchall()
    finally:
        conn.close()


def test_same_asset_contention_at_fleet_scale() -> None:
    signals = tuple(intent(f"S{i:03}") for i in range(68))
    snapshot = account(free_slots=25)
    rows = allocate(batch(*signals, snapshot=snapshot))
    assert rows == allocate(batch(*reversed(signals), snapshot=snapshot))
    winner, *rest = rows
    assert winner.approved_units == 125 and winner.risk_usd == D(".9")
    assert len(rest) == 67
    for row in rest:
        assert row.reasons == ("ranked_out", "asset:DOGE")
        assert row.competitor_ids == (winner.intent_id,)
        assert row.risk_usd == 0
    no_slots = allocate(batch(*signals, snapshot=account(free_slots=0)))
    assert all(row.reasons == ("slot_full",) for row in no_slots)


def test_batch_preparation_freezes_original_rows_and_still_checks_conflicts() -> None:
    original = batch()
    data = ledger.evaluations(original)
    prepared = ledger.prepare_batch(**data)
    first = data["decisions"][0]
    first["outcome"] = "changed"
    conn = sqlite3.connect(":memory:")
    try:
        schema.install(conn)
        with pytest.raises(RuntimeError, match="transaction"):
            ledger.write_batch(conn, prepared)
        conn.execute("BEGIN")
        ledger.write_batch(conn, prepared)
        ledger.write_batch(conn, prepared)
        with pytest.raises(ledger.Conflict, match="batch_identity_conflict"):
            ledger.write_batch(conn, ledger.prepare_batch(**data))
        assert (
            conn.execute(
                "SELECT outcome FROM portfolio_decisions WHERE decision_id=?",
                (first["decision_id"],),
            ).fetchone()[0]
            != "changed"
        )
        conn.rollback()
        for table in ("portfolio_batches", "portfolio_inputs", "portfolio_decisions"):
            assert not conn.execute(f"SELECT 1 FROM {table}").fetchone()
    finally:
        conn.close()


def test_benchmark_closes_and_reproduces_its_own_evidence() -> None:
    from forven.portfolio.benchmark import benchmark

    audit = benchmark(iterations=1)
    assert audit["contention"]["outcomes"] == {"proposed": 1, "skipped": 67}
    for result in audit.values():
        assert result["verified_decisions"] == 68
        assert result["closed_db_bytes"] > 0
        assert (
            result["ms"]["sealed_to_commit"]["max"]
            >= result["ms"]["write_and_commit"]["max"]
        )
