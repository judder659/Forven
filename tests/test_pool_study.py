"""Paired research shares the exact decision function. No performance claims on fixtures."""

import sqlite3
from decimal import Decimal as D

import pytest

from forven.live_pool import admit
from forven.portfolio import trials
from forven.portfolio.examples import T
from forven.portfolio.history import DAY, Frame, Replay
from forven.portfolio.models import Member
from forven.portfolio.pool_example import example, rehearsal
from forven.portfolio.replay import simulate
from forven.portfolio.schema import install
from forven.portfolio.snapshot import seal


def test_predeclared_flat_baseline_and_candidate_cash() -> None:
    tape = rehearsal()
    exp = simulate(tape)
    strict, pool = exp.paths
    assert strict.report["fills"] == 0 and strict.report["shortfall_bps"] is None
    assert pool.report["fills"] == pool.report["closes"] == 4
    assert pool.report["funnel"] == dict.fromkeys(
        (
            "candidates",
            "ungated",
            "size_feasible",
            "proposed",
            "attempts",
            "fills",
            "costed_fills",
            "closes",
        ),
        4,
    )
    assert D(pool.report["net_usd"]) > D(exp.stressed[1].report["net_usd"]) > 0
    score = exp.summary["comparison"]
    assert score["benchmark"] == "cash" and score["flat_control_observed"]
    assert not score["control_superiority_tested"] and score["result"] == "inconclusive"
    assert {"source_unverified", "exploratory_data", "too_few_blocks"} <= set(
        score["reasons"]
    )
    assert score["family_sensitivity"][0]["family"] == "pullback"
    b, settings = example()
    assert pool.batches[0]["decisions"][0]["pool"]["fit"] == admit(b, settings)[
        0
    ].fit.model_dump(mode="json")
    other = tape.model_copy(
        update={"pool": tape.pool.model_copy(update={"cash_comparison": False})}
    )
    assert "zero_fills" in simulate(other).summary["comparison"]["reasons"]
    assert trials.protocol(tape).trial_id != trials.protocol(other).trial_id


def test_late_or_ambiguous_signal_cannot_change_an_earlier_decision() -> None:
    tape = rehearsal(2)
    original = simulate(tape)
    later = tape.frames[2]
    for change in (
        {"available_ms": T + DAY},
        {"ambiguous": True},
        {"fingerprint": "changed"},
    ):
        raw = later.pool_signals[0].model_copy(update=change)
        altered = later.model_copy(update={"pool_signals": (raw,)})
        exp = simulate(
            tape.model_copy(
                update={"frames": (*tape.frames[:2], altered, tape.frames[-1])}
            )
        )
        assert exp.paths[1].batches[:2] == original.paths[1].batches[:2]
        assert (
            exp.paths[1].report["fills"] == 1
            and "terms_missing" in exp.paths[1].report["gaps"]
        )
        assert exp.summary["comparison"]["lower_95_usd"] is None


def test_candidate_without_coverage_or_fills_and_open_cutoff() -> None:
    tape = rehearsal(2)
    for changes, reason in [
        ({"frames": tape.frames[:-1]}, "open_at_cutoff"),
        (
            {
                "frames": tuple(
                    f.model_copy(update={"pool_signals": ()}) for f in tape.frames
                )
            },
            "zero_fills",
        ),
        (
            {"pool": tape.pool.model_copy(update={"min_families": 2})},
            "too_few_families",
        ),
        (
            {
                "frames": (
                    tape.frames[0].model_copy(update={"watcher_down": True}),
                    *tape.frames[1:],
                )
            },
            "watcher_outage",
        ),
    ]:
        assert (
            reason
            in simulate(tape.model_copy(update=changes)).summary["comparison"][
                "reasons"
            ]
        )


def test_registration_scope_and_position_credit() -> None:
    tape = rehearsal(2)
    plan = trials.protocol(tape)
    for patch in [{"comparisons": 1}, {"primary": "strict", "benchmark": "pool"}]:
        with pytest.raises(ValueError):
            trials.Plan.model_validate(
                {
                    **plan.model_dump(),
                    "standards": plan.standards.model_copy(update=patch),
                }
            )
    plan = plan.model_copy(
        update={"pool": plan.pool.model_copy(update={"cash_comparison": False})}
    )
    c = sqlite3.connect(":memory:")
    install(c)
    c.execute("BEGIN IMMEDIATE")
    original = trials.prepare(trials.protocol(tape))
    trials.register(c, original, T - 2)
    other = trials.prepare(plan)
    prospective = tape.model_copy(update={"provenance": "prospective"})
    assignment = trials.assignment(c, prospective, other, "x", T + 5 * DAY)
    assert assignment["reason"] == "trial_not_registered"
    valid = trials.assignment(c, prospective, original, "y", T + 5 * DAY)
    assert valid["reason"] is None and not valid["source_verified"]
    assert (
        trials.assignment(c, prospective, original, "z", T + 6 * DAY)["reason"]
        == "trial_input_changed"
    )


def test_2001_scans_across_chunk_boundary() -> None:
    tape = rehearsal(1)
    frames = [tape.frames[0]]
    for tick in range(1, 2000):
        at = T + tick * 2 + 500
        b, _ = example(at=at)
        empty = seal(
            mode="shadow",
            run_id="test",
            snapshot=b.snapshot,
            policy=b.policy,
            intents=(),
            members=(Member(strategy_id="example", outcome="no_signal"),),
            expected=("example",),
            deadline_ms=at + 500,
        )
        frames.append(
            Frame(batch=empty, regime="test", entries=(), funding_complete=True)
        )
    frames.append(tape.frames[1])
    times = tuple(f.batch.snapshot.as_of_ms for f in frames)
    tape = Replay.model_validate(
        {**tape.model_dump(), "frames": frames, "expected_scans": times}
    )
    assert len(trials.protocol(tape).expected_scans) == 2001
    result = simulate(tape)
    assert all(
        len(p.batches) == 2001 and len({r["batch_id"] for r in p.batches}) == 2001
        for p in result.paths
    )
    assert result.summary["comparison"]["received_scans"] == 2001
    assert not result.summary["comparison"]["missing_scans"]
    with pytest.raises(ValueError):
        Replay.model_validate(
            {**tape.model_dump(), "expected_scans": (*times, times[-1])}
        )


def test_external_flow_uses_pre_flow_mark_not_previous_close() -> None:
    from forven.portfolio.replay import Simulator

    tape = rehearsal(1)
    sim = Simulator(tape, "pool")
    sim.step(tape.frames[0])
    end = tape.frames[1]
    marked = sim.marked({"BTC": end.batch.snapshot.markets[0]})
    yesterday = sim.day_start
    assert marked > sim.previous
    sim.step(end.model_copy(update={"flow_usd": D(250)}))
    assert abs(sim.day_start - yesterday * (marked + 250) / marked) < D("1e-20")
    unchanged = simulate(tape).paths[1].report
    result = sim.finish().report
    assert result["net_usd"] == unchanged["net_usd"] and result["flow_usd"] == "250"
    assert (
        D(result["peak_exit_margin_usd"]) > 0 and D(result["peak_pool_stress_usd"]) > 0
    )
    assert result["max_signal_age_ms"] == 20


def test_missing_midnight_prices_do_not_turn_into_flat_days() -> None:
    from forven.portfolio.pool_example import reservation_example

    tape = reservation_example()
    f = tape.frames[6]
    missing = f.model_copy(update={"opening_prices": {}})
    result = simulate(
        tape.model_copy(update={"frames": (*tape.frames[:6], missing, tape.frames[7])})
    )
    assert result.paths[1].report["gaps"]["opening_prices_missing"] == 1
    assert result.summary["comparison"]["lower_95_usd"] is None
    observed = f.model_copy(update={"opening_prices": {"BTC": D(101000)}})
    run = simulate(
        tape.model_copy(update={"frames": (*tape.frames[:6], observed, tape.frames[7])})
    )
    a = run.paths[1].report
    assert "opening_prices_missing" not in a["gaps"]
    assert sum(map(D, a["daily_usd"].values())) == D(a["net_usd"])


def test_replay_cannot_fill_a_gap_outside_the_exit_collar() -> None:
    tape = rehearsal(1)
    changed = tape.model_copy(update={"exit_slippage_bps": D(210)})
    result = simulate(changed)
    report = result.paths[1].report
    assert (
        report["remaining_positions"] == 1
        and report["safety_incidents"]["exit_outside_collar"]
    )
    assert "open_at_cutoff" in result.summary["comparison"]["reasons"]
