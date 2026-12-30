"""Deterministic local rehearsal. Run with python -m forven.portfolio.rehearse.

No configured profile, network client, scheduler or order signer is required.
The same simulation is available from the operator's portfolio view.
"""

from __future__ import annotations

import json
from typing import Any, Literal

from forven.portfolio import reservations, rollout, settlement, targets
from forven.portfolio.allocation import allocate
from forven.portfolio.dispatch import Receipt, RecordingVenue, dispatch
from forven.portfolio.examples import (
    SCOPE,
    T,
    account,
    batch,
    intent,
    policy,
    rehearsal,
)
from forven.portfolio.execution import Fill
from forven.portfolio.models import ENGINE, Frozen, Quote, identity
from forven.portfolio.replay import simulate
from forven.portfolio.sizing import fmt


class Request(Frozen):
    example: Literal["safety"]


def _timeline() -> dict[str, Any]:
    approved = batch(
        intent(
            "A23",
            worst_price=".1",
            stop=".108",
            fees_per_unit=0,
            full_risk_usd="3.2",
            first_quote=Quote(
                at_ms=T - 50,
                received_ms=T - 30,
                bid=".1",
                ask=".101",
                bid_units=1000,
                ask_units=1000,
            ),
        ),
        mode="rehearsal",
        policy=policy(total_usd=1),
    )
    steps: list[dict] = []

    def capture(stage: str) -> None:
        state = reservations.inspect(SCOPE)
        owner = state["owner"]
        steps.append(
            {
                "stage": stage,
                "owner": owner["state"],
                "policy": owner["revision"],
                "generation": owner["generation"],
                "open_usd": state["open_usd"],
                "reserved_usd": state["reserved_usd"],
                "uncertain": len(state["uncertain"]),
                "protection": bool(
                    state["positions"] and state["positions"][0]["protection_id"]
                ),
            }
        )

    with reservations.isolated() as conn:
        owner = rollout.install(approved, "session-1", T)
        [intent_id] = reservations.reserve(approved, owner, T)
        capture("claimed")
        row = reservations.inspect(SCOPE)["claims"][0]
        reference = settlement.Reference(client_id=row["client_id"], venue_id="venue-1")
        fill = Fill(
            fill_id="fill-1",
            units=40,
            price=".1",
            at_ms=T + 10,
            received_ms=T + 15,
            fee_usd=0,
        )
        protection = settlement.Protection(
            protection_id="stop",
            trade_id="SIM-" + row["decision_id"],
            units=40,
            stop=".108",
            at_ms=T + 20,
        )
        venue = RecordingVenue(
            Receipt(order=reference, fills=(fill,), protection=protection)
        )
        signal = approved.intents[0]
        market = next(m for m in approved.snapshot.markets if m.asset == signal.asset)
        [decision] = allocate(approved)

        def proof() -> reservations.Proof:
            state = reservations.inspect(SCOPE)["owner"]
            return reservations.Proof(
                as_of_ms=T + 2,
                snapshot_id=approved.snapshot.snapshot_id,
                generation=state["generation"],
                policy_revision=approved.policy.revision,
                intent_digest=identity(signal),
                metadata_revision=market.revision,
                asset=market.asset,
                quote=Quote(
                    at_ms=T + 1,
                    received_ms=T + 2,
                    bid=".1",
                    ask=".101",
                    bid_units=1000,
                    ask_units=1000,
                ),
                limit=signal.worst_price,
                mark=market.mark,
                stop=signal.stop,
                units=decision.approved_units,
                step=market.step,
                halted=False,
                gates_clear=True,
                reconciled=True,
                protection_ready=True,
            )

        clock = iter((T, T + 2, T + 4, T + 23))
        outcome = dispatch(owner, intent_id, venue, proof, lambda: next(clock))
        if outcome != "unknown":
            raise ValueError("partial_fill_rehearsal_failed")
        capture("partial")
        generation = reservations.inspect(SCOPE)["owner"]["generation"] + 1
        target = approved.model_copy(
            update={
                "snapshot": account(
                    generation=generation, as_of_ms=T + 40, reconciled=False
                ),
                "policy": approved.policy.model_copy(update={"revision": "r2"}),
            }
        )
        review = rollout.review(owner, target, T + 41, rollback=True)
        phrase = "CONFIRM SIMULATION " + review.review_id
        result = rollout.apply(review, target, "rollback-test", phrase, T + 42)
        if rollout.apply(review, target, "rollback-test", phrase, T + 43) != result:
            raise ValueError("rollback_identity_failed")
        capture("rollback")
        recovered = rollout.recover(owner, "session-2", T + 44, quiescent=True)
        duplicate = settlement.apply_fill(
            recovered,
            intent_id,
            reference,
            fill.model_copy(update={"received_ms": T + 45}),
        )
        if duplicate:
            raise ValueError("duplicate_fill")
        capture("recovered")
        terminal = settlement.Terminal(
            at_ms=T + 46,
            received_ms=T + 48,
            order=reference,
            status="cancelled",
            cumulative_units=40,
            signed_position=-40,
        )
        settlement.settle(recovered, intent_id, terminal)
        capture("cancelled")
        close = Fill(
            fill_id="exit",
            units=40,
            price=".109",
            at_ms=T + 49,
            received_ms=T + 50,
            fee_usd=0,
        )
        settlement.reduce(
            recovered,
            intent_id,
            settlement.Reference(client_id="stop", venue_id="exit"),
            close,
        )
        capture("protected_exit")
        count = conn.execute("SELECT count(*) FROM portfolio_events").fetchone()[0]
        if (
            conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
            or conn.execute("PRAGMA foreign_key_check").fetchone()
        ):
            raise ValueError("invalid_rehearsal_ledger")
    calls = [key for key, _ in venue.calls]
    amounts = [(s["open_usd"], s["reserved_usd"]) for s in steps]
    if (
        calls != ["leverage", "order"]
        or amounts
        != [
            ("0", "0.8"),
            ("0.32", "0.48"),
            ("0.32", "0.48"),
            ("0.32", "0.48"),
            ("0.32", "0"),
            ("0", "0"),
        ]
        or any(not step["protection"] for step in steps[1:5])
    ):
        raise ValueError("conservation_failed")
    return {
        "steps": steps,
        "calls": calls,
        "events": count,
        "duplicate_counted": False,
        "quantity": fmt(decision.approved_units),
        "fill": fmt(fill.units),
        "limit_usd": fmt(approved.policy.total_usd),
        "risk_per_unit_usd": fmt(decision.risk_usd / decision.approved_units),
    }


def _target() -> dict[str, Any]:
    seed = targets.Seed(
        scope=SCOPE,
        asset="DOGE",
        step=1,
        tick=".001",
        minimum_usd=10,
        generation=1,
        carry=0,
        legs=(
            targets.Leg(
                trade_id="first", strategy_id="alpha", signed_units=10, value_usd=100
            ),
            targets.Leg(
                trade_id="second", strategy_id="beta", signed_units=-4, value_usd=40
            ),
        ),
    )
    book = targets.Book(seed)
    action = targets.Change(
        request_id="exit-alpha",
        trade_id="first",
        strategy_id="alpha",
        signed_units=-10,
        kind="exit",
    )
    request = targets.Request(
        event_id="flatten",
        generation=book.generation,
        as_of_ms=T,
        venue_units=book.current,
        limit=10,
        changes=(action,),
    )
    plan = book.plan(request)
    book.apply(request)
    fill = Fill(
        fill_id="reduce",
        units=6,
        price=10,
        at_ms=T + 2,
        received_ms=T + 3,
        fee_usd=".01",
    )
    book.apply(targets.Report(order_id=request.event_id, fill=fill))
    book.apply(
        targets.Observation(
            event_id="lost", generation=book.generation, state="disconnect"
        )
    )
    rebuilt = targets.Book.restore(book.export())
    if (
        plan.phase != "flatten"
        or plan.order_units != -6
        or rebuilt.totals() != book.totals()
        or rebuilt.current
        or rebuilt.incident != "disconnected"
    ):
        raise ValueError("target_restart_failed")
    return {
        "initial_units": fmt(plan.current),
        "target_units": fmt(plan.target),
        "order_units": fmt(plan.order_units),
        "after_fill_units": fmt(rebuilt.current),
        "remainder": fmt(plan.target - rebuilt.current),
        "state": rebuilt.incident,
        "fresh_approval_required": True,
        "fees_usd": rebuilt.totals()["fees_usd"],
    }


def report() -> dict[str, Any]:
    """Run the full example in memory and expose neither keys nor activation authority."""
    allocations = [
        {
            "strategy_id": item.strategy_id,
            "outcome": item.outcome,
            "reasons": list(item.reasons),
            "units": fmt(item.approved_units),
            "risk_usd": fmt(item.risk_usd),
            "minimum_units": fmt(item.minimum_units) if item.minimum_units else None,
        }
        for item in allocate(batch())
    ]
    experiment = simulate(rehearsal()).summary
    outcomes = [
        {
            **{
                key: normal[key]
                for key in (
                    "arm",
                    "candidates",
                    "entry_signals",
                    "suppressed",
                    "exit_triggers",
                    "fills",
                    "closes",
                    "held",
                    "skipped",
                    "net_usd",
                    "fees_usd",
                    "funding_usd",
                    "turnover_usd",
                )
            },
            "higher_fees_net_usd": adverse["net_usd"],
        }
        for normal, adverse in zip(
            experiment["arms"], experiment["adverse"], strict=True
        )
    ]
    payload = {
        "schema_version": 1,
        "engine": ENGINE,
        "provenance": "synthetic",
        "activation_allowed": False,
        "allocations": allocations,
        "recovery": _timeline(),
        "target": _target(),
        "replay": {
            **{
                key: experiment[key]
                for key in (
                    "run_id",
                    "frames",
                    "fee_bps",
                    "adverse_fee_bps",
                    "signal_basis",
                )
            },
            "outcomes": outcomes,
            "retired_minimum": experiment["retired_minimum"],
        },
        "comparison": experiment["comparison"],
    }
    return {**payload, "report_id": identity(payload)}


def main() -> None:
    print(json.dumps(report(), indent=2, sort_keys=True, allow_nan=False))


if __name__ == "__main__":
    main()
