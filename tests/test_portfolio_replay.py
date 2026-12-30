"""Causal paper, shadow and research comparisons. No Exchange client is needed."""

from __future__ import annotations

import threading
from decimal import Decimal as D, localcontext
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from forven.dataeng import jobs
from forven.db import get_db
from forven.portfolio import ledger, read_model, research
from forven.portfolio.examples import T, rehearsal
from forven.portfolio.history import ARMS, AsOfHistory, Frame, Observation, Replay
from forven.portfolio.models import encode
from forven.portfolio.replay import simulate
from forven.portfolio.scorecard import paired_lower_bound
from forven.routers import portfolio


def test_as_of_history_applies_publication_cutoff_before_window_and_revision() -> None:
    rows = tuple(
        Observation(
            stream="price",
            asset=asset,
            interval="4h",
            at_ms=at,
            available_ms=at + 2,
            revision="first",
            value=at**2,
        )
        for at in range(1, 10)
        for asset in ("BTC", "ETH")
    )
    later = rows[0].model_copy(
        update={"available_ms": 9, "revision": "corrected", "value": D(25)}
    )
    h = AsOfHistory((*reversed(rows), later))
    assert h.window("price", "BTC", "4h", 6, 3) == (rows[2], rows[4], rows[6])
    assert h.window("price", "BTC", "4h", 6, 3) == AsOfHistory(rows[:8]).window(
        "price", "BTC", "4h", 6, 3
    )
    assert h.window("price", "BTC", "4h", 10, 10)[0] == later
    assert h.correlation("BTC", "ETH", "4h", 6, 3) == D(1)
    assert h.correlation("BTC", "ETH", "4h", 6, 4) is None


def test_block_bound_is_deterministic_and_multiple_trials_do_not_improve_it() -> None:
    sample = tuple(map(D, range(-4, 10)))
    assert paired_lower_bound(sample[:2], 2) is None
    assert paired_lower_bound(sample, 2, comparisons=5) <= paired_lower_bound(sample, 2)
    assert paired_lower_bound(sample, 2) == paired_lower_bound(sample, 2)
    assert paired_lower_bound((D(2),) * 100, 6) == D(2)


def test_replay_never_opens_a_connection_or_shares_incumbent_fills(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("No I/O belongs in simulation")

    monkeypatch.setattr("socket.socket.connect", forbidden)
    monkeypatch.setattr("forven.db.get_db", forbidden)
    monkeypatch.setattr("forven.db.get_db_immediate", forbidden)
    tape = rehearsal()
    result = simulate(tape)
    assert [p.arm for p in result.paths] == list(ARMS)
    strict, _, _, constrained, ranked, _ = result.paths
    assert strict.report["fills"] == 4 and constrained.report["fills"] == 8
    assert strict.report["net_usd"] != constrained.report["net_usd"]
    assert constrained.report["partials"] == 1 and constrained.report["closes"] == 8
    assert constrained.report["remaining_positions"] == 0
    assert (
        constrained.report["shortfall_usd"] != constrained.report["tight_shortfall_usd"]
    )
    assert not constrained.report["safety_incidents"] and not constrained.report["gaps"]
    assert len(strict.batches[1]["inputs"]["snapshot"]["exposures"]) == 1
    assert len(constrained.batches[1]["inputs"]["snapshot"]["exposures"]) == 2
    assert {
        e["strategy_id"] for e in ranked.batches[1]["inputs"]["snapshot"]["exposures"]
    } == {"A31", "B04"}
    assert not result.summary["activation_allowed"]
    comparison = result.summary["comparison"]
    assert (
        "cash_not_beaten" in comparison["reasons"]
        and comparison["result"] == "inconclusive"
    )
    assert "exploratory_data" in comparison["reasons"]
    for path in result.paths:
        report = path.report
        assert D(report["net_usd"]) == sum(map(D, report["daily_usd"].values()))
        assert D(report["net_usd"]) == sum(
            map(D, report["realized_by_asset_usd"].values())
        )


def test_appending_future_data_cannot_change_earlier_receipts() -> None:
    tape = rehearsal()
    short = tape.model_copy(update={"frames": tape.frames[:3]})
    a = simulate(short)
    b = simulate(tape)
    assert a.run_id != b.run_id
    for x, y in zip(a.paths, b.paths, strict=True):
        assert encode(x.batches) == encode(y.batches[:3])
    future = tape.frames[0].entries[0].horizon.model_copy(update={"bid": D(".001")})
    first = tape.frames[0].entries[0].model_copy(update={"horizon": future})
    changed = tape.frames[0].model_copy(
        update={"entries": (first, *tape.frames[0].entries[1:])}
    )
    c = simulate(short.model_copy(update={"frames": (changed, *short.frames[1:])}))
    assert encode(a.paths[3].batches) == encode(c.paths[3].batches)


@pytest.mark.parametrize("mode", ["paper", "shadow", "replay"])
def test_zero_fills_late_orders_and_caps_are_not_success(mode: str) -> None:
    tape = rehearsal().model_copy(update={"mode": mode, "late_ms": 1})
    result = simulate(tape)
    assert all(
        not p.report["fills"] and p.report["net_usd"] == "0" for p in result.paths
    )
    assert "zero_fills" in result.summary["comparison"]["reasons"]
    assert result.summary["comparison"]["result"] == "inconclusive"


def test_unknown_execution_and_watcher_outage_remain_in_evidence() -> None:
    tape = rehearsal()
    first, second, third = tape.frames[:3]
    kept = first.model_copy(
        update={"entries": tuple(a for a in first.entries if a.asset != "ETH")}
    )
    gap = third.model_copy(update={"watcher_down": True})
    test = tape.model_copy(update={"frames": (kept, second, gap)})
    result = simulate(test)
    report = result.paths[3].report
    assert (
        report["gaps"]["missing_quote"]
        and report["safety_incidents"]["protection_delayed"]
    )
    assert report["remaining_positions"] == 1 and report["shortfall_bps"] is None
    assert {"open_at_cutoff", "safety_incident", "missing_days"} <= set(
        result.summary["comparison"]["reasons"]
    )


def test_refuse_untrusted_mixed_or_oversized_inputs() -> None:
    tape = rehearsal()
    with pytest.raises(ValidationError):
        Replay.model_validate({**tape.model_dump(), "provenance": "holdout"})
    sample = tape.frames[0].model_dump(mode="json")
    sample["batch"]["snapshot"]["scope"]["network"] = "mainnet"
    with pytest.raises(ValidationError, match="simulation_only"):
        Frame.model_validate(sample)
    with pytest.raises(ValidationError, match="out_of_order"):
        Replay.model_validate(
            {**tape.model_dump(), "frames": tuple(reversed(tape.frames))}
        )
    with pytest.raises(ValidationError):
        Replay.model_validate({**tape.model_dump(), "fee_bps": "NaN"})
    with pytest.raises(ValidationError):
        Replay.model_validate({**tape.model_dump(), "equity": 10000000})


def test_replay_isolation_evidence_and_idempotent_restart(forven_db: object) -> None:
    tape = rehearsal()
    experiment = simulate(tape)
    context = Mock()
    context.check_cancel.side_effect = [None, jobs.JobCancelled("stop")]
    with pytest.raises(jobs.JobCancelled):
        research._publish(tape, experiment, context)
    assert not research.runs(10)["items"]
    path = experiment.paths[3].report["run_id"]
    with pytest.raises(LookupError):
        read_model.decisions(mode="replay", run_id=path)
    research._publish(tape, experiment)
    research._publish(tape, experiment)
    rows = read_model.decisions(mode="replay", run_id=path)
    assert rows["total"] == 16
    higher = experiment.stressed[3].report
    assert higher["run_id"] == path + ".adverse"
    assert list(higher["cumulative_usd"].values())[-1] == higher["net_usd"]
    changed = read_model.decisions(mode="replay", run_id=higher["run_id"])
    assert changed["total"] == rows["total"]
    stressed = next(item for item in changed["items"] if item["strategy_id"] == "B04")
    assert read_model.decision(stressed["decision_id"], higher["run_id"])["events"]
    d = next(item for item in rows["items"] if item["strategy_id"] == "B04")
    receipt = read_model.decision(d["decision_id"], path)
    assert receipt["mode"] == "replay" and not receipt["current_trade"]
    assert receipt["simulated_execution"]["state"] == "filled"
    assert receipt["simulated_execution"]["filled_units"] == d["approved_units"]
    earliest = experiment.paths[3].batches[0]["decisions"]
    by_name = {
        item["strategy_id"]: read_model.decision(item["decision_id"], path)
        for item in earliest
    }
    assert by_name["A23"]["simulated_execution"] == {
        "state": "partial",
        "filled_units": "80",
        "fill_price": "0.099",
    }
    assert by_name["A17"]["simulated_execution"]["state"] == "no_order"
    assert {"arrival", "fill", "terminal", "funding", "exit_fill"} <= {
        e["kind"] for e in receipt["events"]
    }
    with pytest.raises(ledger.Conflict):
        read_model.decision(d["decision_id"], "different")
    with get_db() as conn:
        for table in (
            "trades",
            "strategy_probation",
            "portfolio_positions",
            "portfolio_reservations",
        ):
            assert not conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        assert conn.execute("SELECT count(*) FROM portfolio_runs").fetchone()[0] == 1


def test_replay_job_progress_and_operator_cancellation(
    forven_db: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from forven.routers.jobs import router as job_router

    app = FastAPI()
    app.include_router(portfolio.router)
    app.include_router(job_router)
    monkeypatch.setenv("FORVEN_OPERATOR_KEY", "local-op")
    monkeypatch.setenv("FORVEN_API_KEY", "local-key")
    with TestClient(
        app, headers={"X-API-Key": "local-key", "X-Operator-Key": "local-op"}
    ) as client:
        url = "/api/portfolio/replays"
        assert (
            client.post(
                url,
                json={"example": "acceptance"},
                headers={"X-Operator-Key": "invalid"},
            ).status_code
            == 401
        )
        assert (
            client.post(
                url, json={"example": "acceptance", "activate": True}
            ).status_code
            == 422
        )
        assert (
            Replay.model_validate(client.get(url + "/example").json()).run_id
            == rehearsal().run_id
        )
        response = client.post(url, json={"example": "acceptance"})
        assert response.status_code == 202
        job_id = response.json()["id"]
        final = jobs.wait_for(job_id, timeout=20)
        assert final["status"] == "succeeded", final
        current = client.get(f"/api/jobs/{job_id}").json()
        assert current["result_id"] == response.json()["run_id"]
        result = client.get("/api/portfolio/comparisons/" + current["result_id"]).json()
        assert (
            result["from_ms"] == T
            and result["comparison"]["activation_allowed"] is False
        )

        start, finish = threading.Event(), threading.Event()
        original = research.simulate

        def slow(
            tape: Replay, progress: object, *, registration: dict | None = None
        ) -> object:
            start.set()
            finish.wait(10)
            return original(tape, progress, registration=registration)

        monkeypatch.setattr(research, "simulate", slow)
        try:
            tape = rehearsal().model_copy(update={"mode": "paper"})
            replay = client.post(
                url, json={"replay": tape.model_dump(mode="json")}
            ).json()
            assert start.wait(10)
            assert client.delete("/api/jobs/" + replay["id"]).is_success
        finally:
            finish.set()
        assert jobs.wait_for(replay["id"], timeout=5)["status"] == "cancelled"
        assert (
            client.get("/api/portfolio/comparisons/" + replay["run_id"]).status_code
            == 404
        )


def test_profile_contracts_use_frozen_reference_and_independent_limits() -> None:
    from forven.portfolio import profiles
    from forven.portfolio.examples import account, intent, markets, policy

    source = intent("A23", reference_usd=320, sizing_mode="fixed")
    contract = profiles.Contract(
        strategy_id="A23",
        result_revision="result-1",
        known_ms=T - 1000,
        mode="fixed",
        fixed_size=15,
        legs=2,
    )

    def compute(item: profiles.Contract, **kwargs: object):
        signal = source.model_copy(update=kwargs)
        return profiles.apply(
            item,
            signal,
            account(),
            policy(),
            markets()[1],
            occupied=D("148"),
            closed=[],
        )

    fixed = compute(contract)
    assert fixed.reference_usd == 160 and fixed.full_units == 120
    assert (
        fixed.stage_fraction == D("0.25")
        and fixed.full_risk_usd == source.full_risk_usd
    )
    assert fixed.occupied_usd == 148 and fixed.profile_revision
    assert compute(contract, full_units=D(50)).full_units == 50
    with pytest.raises(ValueError, match="profile_mismatch"):
        compute(contract, result_revision="new")
    atr = profiles.Contract(
        strategy_id="A23",
        result_revision="result-1",
        known_ms=T - 1000,
        mode="atr",
        atr_stop_multiplier=2,
        risk_per_trade=".01",
        legs=2,
    )
    with pytest.raises(ValueError, match="atr_unavailable"):
        compute(atr, sizing_mode="atr", atr=D(".0025"), atr_ms=T)
    with pytest.raises(ValueError, match="atr_stop_changed"):
        compute(atr, sizing_mode="atr", atr=D(".01"), atr_ms=T - 500)
    result = compute(atr, sizing_mode="atr", atr=D(".0025"), atr_ms=T - 500)
    assert result.full_risk_usd == D("1.6") and result.full_units == 120


def test_kelly_state_uses_only_its_own_completed_trades() -> None:
    from forven.portfolio.profiles import ClosedReturn, Contract
    from forven.portfolio.replay import Simulator

    tape = rehearsal()
    warmup = tuple(
        ClosedReturn(
            trade_id=str(index),
            closed_ms=T - 50000 + index,
            available_ms=T - 49000 + index,
            gross_return=value,
        )
        for index, value in enumerate((".15", "-.05", ".12"))
    )
    profile = Contract(
        strategy_id="B04",
        result_revision="result-1",
        known_ms=T - 30000,
        mode="kelly",
        kelly_multiplier=".5",
        kelly_lookback=20,
        warmup=warmup,
    )
    with pytest.raises(ValidationError, match="invalid_closed_history"):
        Contract.model_validate(
            {**profile.model_dump(), "warmup": [*warmup, warmup[0]]}
        )
    with pytest.raises(ValidationError, match="future_profile"):
        Replay.model_validate(
            {
                **tape.model_dump(),
                "profiles": [profile.model_copy(update={"known_ms": T + 1})],
            }
        )
    original = tape.model_dump()
    original["profiles"] = tuple(p for p in tape.profiles if p.strategy_id != "B04") + (
        profile,
    )
    for frame in original["frames"]:
        for row in frame["batch"]["intents"]:
            if row["strategy_id"] == "B04":
                row["sizing_mode"] = "kelly"
    replay = Replay.model_validate(original)
    runner = Simulator(replay, "constrained")
    control = Simulator(replay, "constrained")
    for frame in replay.frames[:2]:
        runner.step(frame)
    assert runner.closed[profile.key] == control.closed[profile.key] == profile.seed()
    runner.step(replay.frames[2])
    assert (
        len(runner.closed[profile.key]) == 4
        and control.closed[profile.key] == profile.seed()
    )
    runner.step(replay.frames[3])

    def sized(index: int) -> dict:
        return next(
            i
            for i in runner.path.batches[index]["inputs"]["intents"]
            if i["strategy_id"] == "B04"
        )

    assert sized(0)["closed_count"] == 3 and sized(3)["closed_count"] == 4
    assert sized(0)["profile_history"] != sized(3)["profile_history"]


def test_missing_scans_or_unobserved_funding_veto_inference_even_when_every_day_appears() -> (
    None
):
    tape = rehearsal()
    incomplete = Replay.model_validate(
        {
            **tape.model_dump(),
            "provenance": "prospective",
            "frames": [tape.frames[0], *tape.frames[2:]],
        }
    )
    result = simulate(incomplete)
    summary = result.summary["comparison"]
    assert summary["missing_days"] == []
    assert summary["missing_scans"] == [tape.frames[1].batch.snapshot.as_of_ms]
    assert "scan_coverage" in summary["reasons"] and summary["lower_95_usd"] is None
    assert (
        summary["daily_gain_usd"] is None and summary["adverse_daily_gain_usd"] is None
    )
    assert (
        summary["effective_blocks"] is None
        and "cash_not_beaten" not in summary["reasons"]
    )
    assert summary["result"] == "inconclusive"
    changed = Replay.model_validate(
        {
            **tape.model_dump(),
            "provenance": "prospective",
            "expected_scans": [],
            "frames": [
                tape.frames[0],
                tape.frames[1].model_copy(update={"funding_complete": None}),
                *tape.frames[2:],
            ],
        }
    )
    comparison = simulate(changed)
    score = comparison.summary["comparison"]
    assert "schedule_missing" in score["reasons"]
    assert score["missing_scans"] is None and score["unexpected_scans"] is None
    assert score["daily_gain_usd"] is None and score["lower_95_usd"] is None
    assert comparison.paths[3].report["gaps"]["funding_history_unknown"] == 1
    assert not comparison.summary["activation_allowed"]


def test_missing_contract_cannot_favor_a_prospective_challenger() -> None:
    tape = rehearsal()
    revised = Replay.model_validate(
        {**tape.model_dump(), "provenance": "prospective", "profiles": []}
    )
    comparison = simulate(revised)
    assert comparison.paths[0].report["fills"] > 0
    assert comparison.paths[3].report["fills"] == 0
    assert comparison.paths[3].report["gaps"]["profile_missing"] == 16
    assert "incomplete_evidence" in comparison.summary["comparison"]["reasons"]


def test_a_label_on_imported_history_does_not_establish_pre_registration(
    forven_db: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from forven.portfolio import trials

    tape = Replay.model_validate(
        {**rehearsal().model_dump(), "provenance": "prospective"}
    )
    plan = trials.protocol(tape)
    score = simulate(tape).summary["comparison"]
    assert (
        "trial_not_registered" in score["reasons"] and score["result"] == "inconclusive"
    )
    monkeypatch.setattr(research, "_now", lambda: T - 1000)
    registered = research.register(plan)
    assert registered["registered_ms"] == T - 1000
    assert registered["trial_id"] == plan.trial_id
    early = research._record_input(tape, tape.run_id)
    assert early["reason"] == "trial_window_open"
    monkeypatch.setattr(research, "_now", lambda: plan.standards.end_ms)
    assert research._record_input(tape, tape.run_id) == early
    for field, value in [
        ("fee_bps", "3"),
        ("mode", "shadow"),
        ("late_ms", 100),
        ("profiles", ()),
    ]:
        changed = Replay.model_validate({**tape.model_dump(), field: value})
        result = research._record_input(changed, changed.run_id)
        assert result["reason"] in {"trial_not_registered", "trial_plan_incomplete"}
    assert not research.trial_list()["items"][0]["input_id"]
    with pytest.raises(ValueError, match="trial_registration_window"):
        research.register(plan.model_copy(update={"fee_bps": D(3)}))


def test_distinct_inputs_cannot_replace_a_failed_or_cancelled_forward_trial(
    forven_db: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from forven.portfolio import trials

    tape = Replay.model_validate(
        {**rehearsal().model_dump(), "provenance": "prospective"}
    )
    plan = trials.protocol(tape)
    monkeypatch.setattr(research, "_now", lambda: T - 2000)
    research.register(plan)
    assert research._record_input(rehearsal(), rehearsal().run_id) is None
    changed = tape.model_copy(
        update={
            "frames": (
                tape.frames[0].model_copy(update={"regime": "copied"}),
                *tape.frames[1:],
            )
        }
    )
    assert changed.run_id != tape.run_id
    monkeypatch.setattr(research, "_now", lambda: plan.standards.end_ms)
    with ThreadPoolExecutor(2) as pool:
        inputs = [tape, changed]
        results = list(pool.map(lambda t: research._record_input(t, t.run_id), inputs))
    assert {r["reason"] for r in results} == {None, "trial_input_changed"}
    assert all(
        r["registered_ms"] == T - 2000 and r["source_verified"] is False
        for r in results
    )
    assert all(
        research._record_input(t, t.run_id) == r for t, r in zip(inputs, results)
    )
    selected = next(t for t, r in zip(inputs, results) if r["reason"] is None)
    (row,) = research.trial_list()["items"]
    assert row["input_id"] == selected.run_id and row["run_id"] is None
    registration = research._record_input(selected, selected.run_id)
    simulation = simulate(selected, registration=registration)
    assert simulation.summary["comparison"]["result"] == "inconclusive"
    assert "trial_not_registered" not in simulation.summary["comparison"]["reasons"]
    research._publish(selected, simulation)
    assert research.trial_list()["items"][0]["run_id"] == selected.run_id
    assert research.comparison(selected.run_id)["activation_allowed"] is False


def test_overlapping_trials_cannot_understate_the_selection_count(
    forven_db: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from forven.portfolio import trials

    trial = rehearsal()
    saved = {**trial.standards.model_dump(), "comparisons": 1}
    tape = Replay.model_validate(
        {**trial.model_dump(), "provenance": "prospective", "standards": saved}
    )
    plan = trials.protocol(tape)
    monkeypatch.setattr(research, "_now", lambda: T - 3000)
    research.register(plan)
    research.register(plan.model_copy(update={"fee_bps": D("1.2")}))
    monkeypatch.setattr(research, "_now", lambda: plan.standards.end_ms)
    proof = research._record_input(tape, tape.run_id)
    assert proof["reason"] == "trials_understated" and proof["overlapping_plans"] == 2
    assert (
        proof["reason"]
        in simulate(tape, registration=proof).summary["comparison"]["reasons"]
    )


def test_primary_comparison_does_not_get_replaced_by_the_best_available_alternative() -> (
    None
):
    from forven.portfolio.scorecard import compare

    tape = rehearsal()
    report = simulate(tape).summary
    score = report["comparison"]
    controls = {s["benchmark"]: s for s in score["diagnostics"]}
    assert set(controls) == {"cash", "equal", "strict"}
    assert (
        score["benchmark"] == "strict"
        and controls["strict"]["daily_usd"] == score["daily_gain_usd"]
    )
    assert controls["strict"]["adverse_daily_usd"] == score["adverse_daily_gain_usd"]
    path = next(r for r in report["arms"] if r["arm"] == score["primary"])
    daily = [
        D(v) - tape.standards.operating_cost_usd_per_day
        for v in path["daily_usd"].values()
    ]
    with localcontext() as context:
        context.prec = 48
        assert D(controls["cash"]["excluding_best_usd"]) == (
            sum(daily) - max(daily)
        ) / (len(daily) - 1)
    assert (
        sum(controls["equal"][k] for k in ("ahead", "tied", "behind")) == score["days"]
    )
    equal = next(r for r in report["adverse"] if r["arm"] == "equal")
    equal["daily_usd"].pop(next(iter(equal["daily_usd"])))
    missing = compare(tape, report["arms"], report["adverse"])
    assert missing["lower_95_usd"] == score["lower_95_usd"]
    assert {"available": False, "benchmark": "equal"} in missing["diagnostics"]
    path["gaps"]["price_missing"] = 1
    assert all(
        not r["available"]
        for r in compare(tape, report["arms"], report["adverse"])["diagnostics"]
    )


@pytest.mark.parametrize(
    "stage,offset", [("horizon", -1), ("horizon", 6), ("markout", 6)]
)
def test_benchmark_schedule_uses_declared_instants_without_changing_orders(
    stage: str, offset: int
) -> None:
    from forven.portfolio.replay import Simulator

    tape = rehearsal()
    first = tape.frames[0]
    arrivals = {a.asset: a for a in first.entries}
    doge = arrivals["DOGE"]
    q = getattr(doge, stage)
    arrivals["DOGE"] = doge.model_copy(
        update={stage: q.model_copy(update={"at_ms": q.at_ms + offset})}
    )
    changed = first.model_copy(update={"entries": tuple(arrivals.values())})
    a = Simulator(tape, "constrained")
    b = Simulator(tape, "constrained")
    a.step(first)
    b.step(changed)
    assert a.path.batches == b.path.batches
    assert a.positions == b.positions and a.cash == b.cash
    assert not a.gaps
    if stage == "horizon":
        assert (
            b.gaps["missing_benchmark"] > 0
            and b.finish().report["shortfall_usd"] is None
        )
    else:
        assert (
            b.gaps["missing_markout"] > 0 and b.finish().report["markout_usd"] is None
        )


def test_prospective_plan_cannot_omit_or_rewrite_measurement_times() -> None:
    from forven.portfolio.trials import Plan, protocol

    plan = protocol(rehearsal())
    data = plan.model_dump()
    data["standards"]["benchmark_tolerance_ms"] = 100000
    with pytest.raises(ValueError, match="benchmark_schedule_invalid"):
        Plan.model_validate(data)
    for field in (
        "horizon_after_decision_ms",
        "markout_after_arrival_ms",
        "benchmark_tolerance_ms",
    ):
        data["standards"].pop(field)
    with pytest.raises(ValueError, match="trial_bounds_invalid"):
        Plan.model_validate(data)
    second = plan.model_dump()
    second["standards"]["markout_after_arrival_ms"] += 1
    assert Plan.model_validate(second).trial_id != plan.trial_id


@pytest.mark.parametrize(
    "asset,quote,reason",
    [
        ("ETH", {"bid": D(1950)}, "stop_crossed"),
        ("DOGE", {"bid": D(".098"), "ask": D(".105")}, "stop_crossed"),
        ("ETH", {"ask": D(2041)}, "arrival_outside_limit"),
        ("DOGE", {"bid_units": D(0)}, "arrival_unavailable"),
    ],
)
def test_entry_replay_checks_both_sides_before_counting_an_attempt(
    asset: str, quote: dict, reason: str
) -> None:
    from forven.portfolio.replay import Simulator

    tape = rehearsal()
    first = tape.frames[0]
    arrivals = {a.asset: a for a in first.entries}
    event = arrivals[asset]
    arrivals[asset] = event.model_copy(
        update={"quote": event.quote.model_copy(update=quote)}
    )
    runner = Simulator(tape, "constrained")
    runner.step(first.model_copy(update={"entries": tuple(arrivals.values())}))
    report = runner.finish().report
    assert report["proposed"] == 2 and report["attempts"] == report["fills"] == 1
    assert all(p.intent.asset != asset for p in runner.positions)
    [held] = [e for e in runner.path.events if e["kind"] == "expired"]
    assert held["data"]["submitted_units"] == "0" and held["data"]["hold"] == reason


def _leg_rules(tape: Replay, strategy: str = "A23", **changes: object) -> Replay:
    data = tape.model_dump()
    contract = next(p for p in data["profiles"] if p["strategy_id"] == strategy)
    contract["position_rules"].update(changes)
    return Replay.model_validate(data)


def test_cooldown_depends_on_actual_close_in_each_path_and_survives_adverse_rerun() -> (
    None
):
    from forven.portfolio.history import DAY
    from forven.portfolio.trials import protocol

    tape = rehearsal()
    changed = _leg_rules(tape, cooldown_ms=DAY)
    assert protocol(tape).trial_id != protocol(changed).trial_id
    result = simulate(changed)
    assert result.summary["signal_basis"] == "raw_triggers"
    for paths in (result.paths, result.stressed):
        strict, _, _, constrained, ranked, _ = paths
        # Only the constrained book filled A23 on day one. The rival A31
        # receives the next opportunity while A23 waits after that close.
        assert not strict.report["suppressed"] and not ranked.report["suppressed"]
        assert constrained.report["suppressed"] == {"exit_cooldown": 2}
        assert constrained.report["entry_signals"] == 14
        assert constrained.report["candidates"] == 16
        assert constrained.report["eligible"] == 14
        assert constrained.report["held"] == 2
        assert constrained.report["fills"] == 8
        day_two = {d["strategy_id"]: d for d in constrained.batches[3]["decisions"]}
        assert day_two["A23"]["outcome"] == "held"
        assert day_two["A23"]["reasons"] == ["exit_cooldown"]
        held = next(
            e
            for e in constrained.events
            if e["subject"] == day_two["A23"]["decision_id"]
        )
        assert held["kind"] == "signal_held"
        assert held["data"]["closed_ms"] == tape.frames[2].batch.snapshot.as_of_ms
        assert held["data"]["cooldown_end_ms"] == held["data"]["closed_ms"] + DAY
        assert day_two["A31"]["outcome"] == "proposed"
        assert constrained.report["exit_triggers"] == {"signal": 8}
    # Re-entry at the deadline is allowed. The clock starts when the last
    # unit has closed, not when the original signal appeared.
    exact = _leg_rules(tape, cooldown_ms=16 * 3_600_000)
    assert not simulate(exact).paths[3].report["suppressed"]


def test_timed_exit_uses_fill_time_and_partial_exits_do_not_start_cooldown() -> None:
    from forven.portfolio.replay import Simulator

    limit = 4 * 3_600_000 - 20
    tape = _leg_rules(rehearsal(), max_holding_ms=limit)
    data = tape.model_dump()
    phase = data["frames"][1]
    doge = next(
        m for m in phase["batch"]["snapshot"]["markets"] if m["asset"] == "DOGE"
    )
    doge["quote"]["ask_units"] = 25
    tape = Replay.model_validate(data)
    book = Simulator(tape, "constrained")
    before = Simulator(_leg_rules(tape, max_holding_ms=limit + 1), "constrained")
    for frame in tape.frames[:2]:
        book.step(frame)
        before.step(frame)
    assert not before.exit_reasons
    assert book.exit_reasons == {"holding_period": 1}
    leg = ("A23", "DOGE")
    assert leg not in book.closed_at
    p = next(p for p in book.positions if p.intent.strategy_id == "A23")
    assert p.pending_exit and p.units == 55
    assert book.incidents["partial_exit"] == 1
    book.step(tape.frames[2])
    assert book.closed_at[leg] == tape.frames[2].batch.snapshot.as_of_ms
    assert not book.positions
    assert book.exit_reasons == {"holding_period": 1, "signal": 1}
    events = [
        e["data"]
        for e in book.path.events
        if e["kind"] == "exit_trigger" and e["subject"] == p.decision_id
    ]
    assert [e["reason"] for e in events] == ["holding_period", "pending"]
    assert events[0]["held_ms"] == limit


def test_opposite_signal_closes_only_its_own_leg_and_same_scan_entry_requires_permission() -> (
    None
):
    from forven.portfolio.replay import Simulator

    tape = _leg_rules(rehearsal(), exit_on_opposite=True)
    data = tape.model_dump()
    first, second = [f["batch"] for f in data["frames"][:2]]
    at = second["snapshot"]["as_of_ms"]
    raw = next(i for i in first["intents"] if i["strategy_id"] == "A23")
    second["intents"] = [
        {
            **raw,
            "bar_ms": at - 100,
            "known_ms": at - 20,
            "cutoff_ms": at - 100,
            "expires_ms": at + 1000,
            "side": "long",
            "stop": ".045",
            "worst_price": ".051",
        }
    ]
    next(m for m in second["members"] if m["strategy_id"] == "A23")["outcome"] = (
        "candidates"
    )
    tape = Replay.model_validate(data)
    book = Simulator(tape, "constrained")
    control = Simulator(_leg_rules(tape, exit_on_opposite=False), "constrained")
    reentry = Simulator(_leg_rules(tape, reenter_on_exit=True), "constrained")
    for frame in tape.frames[:2]:
        for path in (book, control, reentry):
            path.step(frame)
    assert book.exit_reasons == {"opposite_signal": 1}
    assert [p.intent.strategy_id for p in book.positions] == ["B04"]
    assert book.suppressed == {"exit_this_scan": 1}
    assert not control.exit_reasons and len(control.positions) == 2
    assert control.suppressed == {"position_open": 1}
    assert reentry.exit_reasons == {"opposite_signal": 1}
    assert not reentry.suppressed
    assert reentry.path.batches[1]["inputs"]["intents"][0]["gate"] is None


def test_recorded_candidates_are_exploratory_and_future_exits_cannot_free_a_slot() -> (
    None
):
    from forven.portfolio.replay import Simulator

    tape = rehearsal()
    data = tape.model_dump()
    for profile in data["profiles"]:
        del profile["position_rules"]
    recorded = Replay.model_validate(data)
    result = simulate(recorded)
    assert result.summary["signal_basis"] == "recorded"
    assert "position_rules_missing" in result.summary["comparison"]["reasons"]
    assert result.summary["comparison"]["result"] == "inconclusive"
    book = Simulator(tape, "constrained")
    book.step(tape.frames[0])
    leg = tape.frames[1].model_dump()
    leg["exit_legs"] = [("A23", "ETH")]
    book.step(Frame.model_validate(leg))
    assert not book.exit_reasons
    other = Simulator(tape, "constrained")
    other.step(tape.frames[0])
    leg["exit_legs"] = [("A23", "DOGE")]
    other.step(Frame.model_validate(leg))
    assert other.exit_reasons == {"signal": 1}
    assert [p.intent.strategy_id for p in other.positions] == ["B04"]
    leg["batch"]["snapshot"]["markets"][0]["at_ms"] = (
        leg["batch"]["snapshot"]["as_of_ms"] + 1
    )
    with pytest.raises(ValidationError, match="future_market"):
        Frame.model_validate(leg)
    data = tape.model_dump()
    data["frames"][0]["batch"]["intents"][0]["known_ms"] = T + 1
    with pytest.raises(ValidationError, match="future_trigger"):
        Replay.model_validate(data)
    data = tape.model_dump()
    data["frames"][0]["batch"]["intents"][0]["gate"] = "position_open"
    with pytest.raises(ValidationError, match="preconditioned_trigger"):
        Replay.model_validate(data)


def test_retired_minimum_reconstruction_is_separate_from_every_simulated_order() -> (
    None
):
    from forven.portfolio import retired

    tape = rehearsal()
    report = retired.impact(tape)
    assert report["events"] == 12
    assert report["increased"] == 4 and report["unchanged"] == 8
    assert report["missing"] == report["above_full"] == report["cap_refusals"] == 0
    # A17 previously requested four units at $2. The old $10.50 threshold
    # would round up to 5.3. Each unit has $0.18 of risk at the original mark.
    assert report["requested_mean_usd"] == "0.72"
    assert report["retired_mean_usd"] == "0.954"
    assert all(r["difference_usd"] == "0.234" for r in report["largest_increases"])
    data = tape.model_dump()
    for frame in data["frames"]:
        frame["retired_minima"] = []
    without = Replay.model_validate(data)
    unknown = retired.impact(without)
    assert unknown["events"] == unknown["missing"] == 12
    assert unknown["retired_mean_usd"] is None and unknown["requested_mean_usd"] is None
    old, new = simulate(tape), simulate(without)
    assert old.run_id != new.run_id
    for a, b in zip(old.paths + old.stressed, new.paths + new.stressed, strict=True):
        assert encode(a.batches) == encode(b.batches)
        assert encode(a.events) == encode(b.events)
    assert old.summary["comparison"] == new.summary["comparison"]
    assert all(p.arm != "retired" for p in old.paths)
    assert old.summary["activation_allowed"] is False


def test_retired_rule_replays_the_original_order_cap_and_rejects_unmatched_evidence() -> (
    None
):
    from forven.portfolio import retired
    from forven.portfolio.models import EntryIntent

    data = rehearsal().model_dump()
    frame = data["frames"][0]
    raw = next(i for i in frame["batch"]["intents"] if i["strategy_id"] == "A17")
    raw["legacy_units"] = D("2")
    key = EntryIntent.model_validate(raw).intent_id
    basis = next(r for r in frame["retired_minima"] if r["intent_id"] == key)
    basis["risk_cap_usd"] = "0.954"
    impact = retired.impact(Replay.model_validate(data))
    assert impact["above_full"] == 1 and impact["increased"] == 4
    assert impact["largest_increases"][0]["above_full"]
    basis["risk_cap_usd"] = "0.953999"
    impact = retired.impact(Replay.model_validate(data))
    assert impact["cap_refusals"] == 1 and impact["increased"] == 3
    assert not impact["above_full"]
    frame["retired_minima"] = (*frame["retired_minima"], basis)
    with pytest.raises(ValidationError, match="unmatched_minimum_basis"):
        Replay.model_validate(data)


@pytest.mark.parametrize("outcome", ["held", "skipped"])
def test_no_simulated_submission_is_distinct_from_a_missing_fill(outcome: str) -> None:
    from forven.portfolio.execution import simulated_execution

    no_order = {"state": "no_order", "filled_units": None, "fill_price": None}
    assert (
        simulated_execution({"outcome": outcome, "approved_units": "0"}, []) == no_order
    )
    assert (
        simulated_execution({"outcome": outcome, "approved_units": "1"}, [])["state"]
        == "unknown"
    )
    proposal = {"outcome": "proposed", "approved_units": "10"}
    assert simulated_execution(proposal, [])["state"] == "unknown"
    terminal = {"kind": "terminal", "payload": {"units": "0", "remainder": "10"}}
    rejected = {"kind": "refused", "payload": {"submitted_units": "10"}}
    assert simulated_execution(proposal, [rejected, terminal]) == {
        "state": "refused",
        "filled_units": "0",
        "fill_price": None,
    }
    assert (
        simulated_execution(
            proposal,
            [{"kind": "expired", "payload": {"submitted_units": "0"}}, terminal],
        )
        == no_order
    )
    placed = {**rejected, "kind": "arrival"}
    assert simulated_execution(proposal, [placed, terminal])["state"] == "unfilled"
    assert (
        simulated_execution(proposal, [placed, terminal, terminal])["state"]
        == "unknown"
    )


def test_simulated_receipt_checks_all_entry_fills_and_terminal_remainder() -> None:
    from forven.portfolio.execution import simulated_execution

    proposal = {"outcome": "proposed", "approved_units": "10"}
    events = [
        {"kind": "arrival", "payload": {"submitted_units": "10"}},
        {"kind": "fill", "payload": {"units": "2", "price": "100"}},
        {"kind": "fill", "payload": {"units": "4", "price": "103"}},
        {"kind": "terminal", "payload": {"units": "6", "remainder": "4"}},
        {"kind": "exit_fill", "payload": {"units": "6", "price": "120"}},
    ]
    assert simulated_execution(proposal, events) == {
        "state": "partial",
        "filled_units": "6",
        "fill_price": "102",
    }
    for bad in (
        events[:3],
        events[1:],
        events[:2] + events[3:],
        events[0:1] + events[1:2] * 2 + events[2:],
    ):
        assert simulated_execution(proposal, bad)["state"] == "unknown"
    events[3]["payload"]["remainder"] = "0"
    assert simulated_execution(proposal, events)["state"] == "unknown"
    events[0]["payload"]["submitted_units"] = "6"
    proposal["approved_units"] = "6"
    assert simulated_execution(proposal, events)["state"] == "filled"
