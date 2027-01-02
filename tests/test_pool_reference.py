"""Use independent kernel outcomes, prior-cycle observations and real decision receipts."""

from __future__ import annotations

from contextlib import closing
from decimal import Decimal as D
from decimal import localcontext

import pytest

from forven.portfolio import pool_drill, pool_study
from forven.portfolio import pool_lifecycle as life
from forven.portfolio.examples import T
from forven.portfolio.ledger import Conflict
from forven.portfolio.pool_example import rehearsal
from forven.portfolio.replay import Simulator
from tests.pool_book import book
from tests.pool_fixtures import make_batch
from tests.test_pool_lifecycle import _cycle


def test_settlement_uses_unsized_net_return_and_as_of_cost_corrections() -> None:
    with closing(pool_drill._Rehearsal()) as d:
        d.enroll()
        d.switch()
        d.execute("A", D(100000), T, close=False)
        d.execute("B", D(100000), T + 20, close=False)
        d.control("pause", T + 30)
        d.execute("B", D(90000), T + 40, close=True)
        d.execute("A", D(110000), T + 60, close=True)
        a = life.get(d.c, d.scope, "A")
        b = life.get(d.c, d.scope, "B")
        # Each opening notional is $100. Both pay 20 cents in fees. A pays two funding debits, B earns one credit.
        assert life.gross_history(d.c, d.scope, a, T + 55) == ()
        assert life.gross_history(d.c, d.scope, a, T + 70) == (D(".096"),)
        assert life.gross_history(d.c, d.scope, b, T + 70) == (D(".099"),)
        cycle_id = d.c.execute(
            "SELECT cycle_id FROM pool_cycles WHERE strategy='A'"
        ).fetchone()[0]
        for n in range(2):
            life.correct_cash(
                d.c, d.w, "A", cycle_id, "correction", D("-.2"), T + 75 + n
            )
        assert life.gross_history(d.c, d.scope, a, T + 74) == (D(".096"),)
        assert life.gross_history(d.c, d.scope, a, T + 75) == (D(".094"),)
        assert life.gross_history(d.c, d.scope, b, T + 80) == (D(".099"),)


def test_delayed_closes_and_unknown_leverage_never_enter_kelly_history() -> None:
    batch, config = make_batch(equity="2000", stage="select", cap=".01")
    c, w, access = book(batch, config)
    with closing(c):
        a = access["S1"]
        cycle = _cycle(
            a, 1, "2", opening_value=100, strategy_leverage=3, gross_return=".06"
        )
        state = life.settle(c, w, "S1", cycle, T + 20)
        assert life.gross_history(c, w.account, state, T + 19) == ()
        assert life.gross_history(c, w.account, state, T + 20) == (D(".06"),)
        bad = _cycle(a, 21, "2", gross_return=".02")
        state = life.settle(c, w, "S1", bad, T + 30)
        with pytest.raises(Conflict, match="basis_unknown"):
            life.gross_history(c, w.account, state, T + 30)


def test_replay_kelly_observation_after_fees_and_funding_and_time_cutoff() -> None:
    tape = rehearsal(1)
    runner = Simulator(tape, "pool")
    first, last = tape.frames
    runner.step(first)
    p = runner.positions[0]
    key = p.intent.strategy_id, p.intent.result_revision
    assert runner.closed[key] == []
    runner.step(last.model_copy(update={"funding": (("BTC", D(".001")),)}))
    with localcontext() as ctx:
        ctx.prec = 48
        wanted = (
            D("101988.8001")
            - D(100001)
            - (D("101988.8001") + D(100001)) * D(".0004")
            - D(102000) * D(".001")
        ) / D(100001)
    assert runner.closed[key] == [wanted]
    action = first.batch.intents[0]
    profile = tape.profiles[0].model_copy(
        update={"mode": "kelly", "kelly_multiplier": D(".5"), "kelly_lookback": 10}
    )

    def terms(at: int, gap: bool = False) -> dict:
        return pool_study.settings(
            tape.pool,
            first.batch,
            first.pool_signals,
            {key: profile},
            runner.closed,
            {},
            history_at={key: [at]},
            history_gaps={key} if gap else set(),
        ).requests

    assert terms(action.cutoff_ms + 1)[action.intent_id].closes == ()
    assert terms(action.cutoff_ms)[action.intent_id].closes == (wanted,)
    assert not terms(action.cutoff_ms, True)


def test_capacity_miss_never_becomes_a_late_open_or_a_phantom_close() -> None:
    from forven.portfolio.history import Frame
    from forven.portfolio.pool_example import preference

    tape = rehearsal(2)
    first, expired, fresh, close = tape.frames
    expired = expired.model_copy(update={"flow_usd": D(500)})
    hold = preference("9").model_copy(update={"expires_ms": T + 100})
    runner = Simulator(tape, "pool", reservation=hold)
    runner.step(first)
    row = runner.path.batches[0]["decisions"][0]
    assert row["reasons"] == ["pool_stress"] and row["approved_units"] == "0"
    runner.step(expired)
    assert runner.cash == D(1500) and not runner.positions and not runner.pinned
    assert not runner.closed_at and not any(runner.closed.values())
    # Restart solely from the immutable prefix. Never restore a hypothetical position.
    recover = Simulator(tape, "pool", reservation=hold)
    for frame in (first, expired):
        recover.step(Frame.model_validate_json(frame.model_dump_json()))
    for frame in (fresh, close):
        runner.step(frame)
        recover.step(frame)
        assert runner.path == recover.path
    path = recover.finish()
    assert path == runner.finish()
    assert path.report["fills"] == path.report["closes"] == 1
    order = path.batches[2]["decisions"][0]
    assert (
        row["intent_id"] != order["intent_id"] and order["approved_units"] == "0.00022"
    )
    assert path.report["net_usd"] == "0.4195409195912"


@pytest.mark.parametrize("interval", [180, 3], ids=["monthly", "twice_daily"])
def test_4h_strategy_actions_match_independent_bar_kernel(interval: int) -> None:
    """Replay the same flat, liquid thirty-day sequence under two signal schedules."""
    import pandas as pd

    from forven.portfolio.history import Arrival, Frame
    from forven.portfolio.models import Member
    from forven.portfolio.pool_example import example
    from forven.portfolio.pool_study import SignalFact
    from forven.portfolio.snapshot import seal
    from forven.strategies import execution_kernel
    from forven.strategies.base import DirectionalSignals
    from forven.strategies.sizing import normalize_execution_controls

    bar_ms = 4 * 3600000
    starts = tuple(range(1, 182, interval))
    index = pd.date_range(
        pd.Timestamp(T - bar_ms, unit="ms", tz="UTC"), periods=184, freq="4h"
    )
    candles = pd.DataFrame(
        100000.0, index=index, columns=["open", "high", "low", "close"]
    )
    signals = DirectionalSignals.empty(index)
    for tick in starts:
        signals.long_entries.iloc[tick - 1] = True
        signals.long_exits.iloc[tick] = True
    controls = normalize_execution_controls(
        dict(
            sizing_mode="fraction",
            risk_per_trade=0.01,
            stop_loss_pct=5,
            take_profit_pct=20,
        )
    )
    original = execution_kernel.simulate(
        candles,
        signals,
        0,
        1,
        regimes=None,
        round_trip_drag=0.0008,
        trade_mode="long_only",
        allowed_modes=("long",),
        ec=controls,
        initial_capital=1000,
    )
    assert not original.open_positions and len(original.closed_trades) == len(starts)
    template = rehearsal(31)
    tape = template.model_copy(update={"exit_slippage_bps": D(0)})
    runner = Simulator(tape, "pool")
    closed = []
    for tick in range(1, 183):
        at = T + (tick - 1) * bar_ms
        b, _ = example(at=at)
        item = b.intents[0]
        market = b.snapshot.markets[0]
        q = market.quote
        sell = q.model_copy(update={"bid": D(100000)})
        bid = q.model_copy(
            update={"ask": D(100000), "at_ms": at + 20, "received_ms": at + 20}
        )
        entering = tick in starts
        exiting = tick - 1 in starts
        if not entering:
            b = seal(
                mode="shadow",
                run_id="reference",
                snapshot=b.snapshot.model_copy(
                    update={"markets": (market.model_copy(update={"quote": sell}),)}
                ),
                policy=b.policy,
                intents=(),
                members=(Member(strategy_id="example", outcome="no_signal"),),
                expected=("example",),
                deadline_ms=at + 2500,
            )
        confirmation = bid.model_copy(
            update={"at_ms": at + 400, "received_ms": at + 400}
        )
        step = Frame(
            batch=b,
            regime="test",
            funding_complete=True,
            entries=(
                Arrival(
                    asset="BTC", quote=bid, horizon=confirmation, markout=confirmation
                ),
            )
            if entering
            else (),
            exit_strategies=("example",) if exiting else (),
            pool_signals=(
                SignalFact(
                    intent=item.intent_id,
                    available_ms=item.known_ms,
                    reference=100000,
                    fingerprint=tape.pool.templates[0].fingerprint,
                    protected_ms=at + 30,
                ),
            )
            if entering
            else (),
        )
        before = runner.cash
        runner.step(step)
        receipt = runner.path.batches[-1]["decisions"]
        assert bool(receipt) == entering, (tick, step, receipt)
        if entering:
            reference = original.closed_trades[len(closed)]
            assert reference["entry_bar"] == tick and reference["entry_price"] == 100000
            assert (
                receipt[0]["outcome"] == "proposed" and receipt[0]["tier"] == "0.5"
            ), (tick, step, receipt)
            # The kernel sizes 20% of the basis. The pool applies the valid half trial exactly once.
            assert reference["size_fraction_raw"] == 0.01 / 0.05
            lots = int(before * D(".15") * D(".20") * D(".5"))
            assert D(receipt[0]["approved_units"]) == D(lots) / 100000
            assert runner.positions[0].price == D(100000)
        if exiting:
            reference = original.closed_trades[len(closed)]
            assert reference["entry_bar"] + reference["bars_held"] == tick
            assert reference["exit_price"] == 100000 and not runner.positions
            closed.append(runner.closed[tape.profiles[0].key][-1])
    assert (
        closed
        == [D(str(r)) for r in original.closed_gross]
        == [D("-.0008")] * len(starts)
    )
