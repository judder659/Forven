"""Ten full UTC days in a private in-memory fixture. No production data or authority."""

from __future__ import annotations
import sqlite3
from decimal import Decimal as D

import pytest

from forven.exchange.pool_live import forward as f, feed, signals
from forven.portfolio import pool_campaign as campaign, trials
from forven.portfolio.history import DAY, Arrival, Frame
from forven.portfolio.ledger import Conflict
from forven.portfolio import pool_path
from forven.portfolio.models import identity
from forven.portfolio.pool_example import example, rehearsal, _quote
from tests.pool_private import BUILD, NOW
from tests.pool_pilot import Pilot

END = NOW // DAY * DAY
START = END - 10 * DAY
DECLARED = START - 50000


def study(l: Pilot) -> f.Registered:
    m = l.m
    c = m.cohort[0]
    p = trials.protocol(rehearsal())
    s = p.standards.model_copy(
        update={
            "declared_ms": DECLARED,
            "development_end_ms": DECLARED - 1,
            "evaluation_ms": START,
            "end_ms": END,
            "min_blocks": 5,
        }
    )
    d = p.pool
    temp = d.templates[0].model_copy(
        update={
            "fingerprint": c.tracking.key,
            "known_ms": c.tracking.bound_ms,
            "tested_equity": 2000,
        }
    )
    d = d.model_copy(
        update={
            "routes": m.routes,
            "templates": (temp,),
            "limits": m.limits,
            "cohort": m.design,
            "minimum_balance": 1500,
            "maximum_balance": 2500,
            "source_manifest": identity("sensor"),
        }
    )
    policy = m.policy.model_copy(update={"scope": p.policy.scope})
    expected = tuple(START + slot * DAY // 6 + 1000 for slot in range(60))
    p = trials.Plan.model_validate(
        p.model_copy(
            update={
                "standards": s,
                "pool": d,
                "fee_bps": 5,
                "initial": trials.Basis(
                    equity_usd=2000,
                    start_usd=2000,
                    high_water_usd=2000,
                    daily_floor_usd=1940,
                    drawdown_floor_usd=1900,
                ),
                "profiles": (c.terms.contract,),
                "policy": policy,
                "expected_scans": expected,
            }
        )
    )
    design = f.Design(
        mandate=m,
        comparison=p,
        sources=campaign.Registration(
            review="fixture",
            manifest=d.source_manifest,
            recorder=l.trust.observer.name,
            scope=policy.scope.key,
            capture_lag_ms=3000,
            sources={n: identity("example", n) for n in campaign.REQUIRED},
        ),
    )
    return f.Registered(
        design=design,
        registration=l.seal("register", design.protocol().key, DECLARED + 10),
    )


def sources(l: Pilot, d: f.Design, k: int) -> tuple[feed.Reading, f.Measurements]:
    p = d.comparison
    m = d.mandate
    at = p.expected_scans[k]
    closing = bool(k % 2)
    c = m.cohort[0]
    spec = c.tracking
    price = D(102000 if closing else 100000)
    b, _ = example(D(2000), price=price, at=at)
    mk = b.snapshot.markets[0].model_copy(update={"revision": m.routes[0].revision})
    mk = mk.model_copy(
        update={
            "upper_price": max(mk.quote.ask, mk.mark) * (1 + m.limits.max_ioc),
            "tick": D(".1"),
        }
    )
    snap = b.snapshot.model_copy(update={"markets": (mk,)})
    i = b.intents[0].model_copy(
        update={
            "metadata_revision": m.routes[0].revision,
            "ordinal": 0,
            "cutoff_ms": at - 1000,
            "bar_ms": at - 1000,
        }
    )
    market = Arrival(
        asset="BTC",
        quote=_quote(at + 20, price),
        horizon=_quote(at + 400, price),
        markout=_quote(at + 400, price),
    )
    indicator = signals.Indication(
        strategy=spec.strategy,
        asset=spec.asset,
        result=spec.result,
        binding=spec.key,
        evaluation=identity(at),
        reference=price,
        known_ms=i.known_ms,
        bar_ms=i.bar_ms,
        cutoff_ms=i.cutoff_ms,
        exits={"long": i.cutoff_ms} if closing else {},
        entry=None if closing else "long",
        exit=False,
        review=l.review().model_copy(update={"checked_ms": i.known_ms}),
    )
    reading = feed.Reading(
        design=m.design, observed_ms=i.known_ms, reports=(indicator,)
    )
    spans = []
    if k:
        start = p.expected_scans[k - 1]
        while start < at:
            end = min((start // pool_path.HOUR + 1) * pool_path.HOUR, at)
            hour = end % pool_path.HOUR == 0
            old = D(100000 if closing else 102000)
            earlier = pool_path.Point(at_ms=start + 500, mark=old)
            spans.append(
                pool_path.Span(
                    asset=spec.asset,
                    since_ms=start,
                    end_ms=end,
                    mark=old if hour else price,
                    high=earlier,
                    low=earlier,
                    count=(end - start) // 500,
                    max_gap_ms=500,
                    source=identity("ticks", end),
                    quote=None if hour else mk.quote,
                    funding=pool_path.Settlement(
                        oracle=old,
                        rate=0,
                        oracle_source=identity("oracle", end),
                        rate_source=identity("rate", end),
                    )
                    if hour
                    else None,
                )
            )
            start = end
    measured = f.Measurements(
        trial_id=p.trial_id,
        manifest=d.sources.manifest,
        snapshot=snap,
        regime="test",
        entries=() if closing else (market,),
        incumbent={}
        if closing
        else {
            spec.strategy: f.BenchmarkSize(
                units=0, reference_usd=40, risk_usd=1, first_quote=i.first_quote
            )
        },
        protected_ms={} if closing else {spec.strategy: at + 30},
        watch=tuple(spans),
        opening_prices={},
        flow_usd=0,
        funding_complete=True,
        monitored_since_ms=p.expected_scans[k - 1] if k else START,
        observed_ms=at + 410,
        continuous=True,
        explained=True,
        unauthorized=0,
        duplicates=0,
        missed_stops=0,
        unresolved=0,
        market_source=identity("market", at),
        account_source=identity("account", at),
        arrival_source=identity("arrival", at),
        incumbent_source=identity("incumbent", at),
        operating_log=identity("monitor", at),
    )
    return reading, measured


def obs(l: Pilot, d: f.Design, k: int) -> f.Observation:
    return f.assemble(d, *sources(l, d, k))


def pulse(r: f.Recorder, at: int) -> f.Health:
    return f.Health(
        campaign=r.trial,
        since_ms=at - 60000,
        at_ms=at,
        market=True,
        scanner=True,
        incumbent=True,
        protection=True,
        differences_explained=True,
        incidents=(),
        source=identity("health", at),
    )


@pytest.fixture
def recording(monkeypatch: pytest.MonkeyPatch) -> tuple[Pilot, f.Recorder]:
    monkeypatch.setenv("FORVEN_ALLOCATION_MODE", "pool")
    l = Pilot()
    c = sqlite3.connect(":memory:", isolation_level=None)
    reg = study(l)
    r = f.Recorder(c, l.trust, reg, BUILD, l.principals["observer"])
    return l, r


def test_real_time_checks_and_zero_transport(recording: tuple) -> None:
    l, r = recording
    with pytest.raises(Conflict, match="prospective_start_required"):
        r.start(START + 1)
    r.start(DECLARED + 100)
    with pytest.raises(Conflict, match="campaign_open"):
        r.finish(START + 1)
    first = obs(l, r.d, 0)
    with pytest.raises(Conflict, match="monitoring_gap"):
        r.heartbeat(pulse(r, START + 60001), START + 60001)
    with pytest.raises(Conflict, match="invalid_prospective_frame"):
        r.capture(first, START + 8000)
    now = first.receipt.observed_ms
    with pytest.raises(Conflict, match="observed_scope"):
        r.capture(
            first.model_copy(
                update={"reading": first.reading.model_copy(update={"reports": ()})}
            ),
            now,
        )
    future = obs(l, r.d, 1)
    with pytest.raises(Conflict, match="missed_registered_scan"):
        r.capture(future, future.receipt.observed_ms)
    assert r.capture(first, now)
    assert not r.capture(first, now + 1)
    with pytest.raises(Conflict, match="rewritten"):
        r.capture(
            first.model_copy(update={"incumbent_source": identity("different")}),
            now + 5,
        )
    with pytest.raises(Conflict, match="monitoring_incomplete"):
        r.finish(END)
    assert not l.v.posts and not l.v.logs


def test_ten_day_signed_comparison_and_tamper_detection(recording: tuple) -> None:
    l, r = recording
    r.start(DECLARED + 100)
    events = iter(enumerate(r.d.comparison.expected_scans))
    scan = next(events)
    for at in range(START + 60000, END + 1, 60000):
        while scan and scan[1] < at:
            v = obs(l, r.d, scan[0])
            r.capture(v, v.receipt.observed_ms)
            scan = next(events, None)
        r.heartbeat(pulse(r, at), at)
    assert r.status()["observed"] == 60
    answer = r.finish(END + 100)
    assert len(answer.study.signals) == 30 and len(answer.study.days) == 10
    assert answer.study.fills and answer.study.adverse_fills
    assert answer.study.benchmark_fills == 0 and answer.declaration.cash_benchmark
    answer.observed.check(l.trust, "observations", answer.study.key, END + 150)
    r.c.execute("DELETE FROM observations WHERE number=5")
    with pytest.raises(Conflict, match="recorder_chain_changed"):
        r.finish(END + 200)
    assert not l.v.posts and not l.v.logs


@pytest.mark.parametrize(
    "mode",
    ["missing", "invented", "wrong_side", "prior_candle", "schedule_gap", "duplicate"],
)
def test_observed_exits_must_be_complete_directional_and_timely(
    recording: tuple, mode: str
) -> None:
    l, r = recording
    value = obs(l, r.d, 1 if mode != "invented" else 0)
    frame = value.receipt.frame
    key = r.d.mandate.cohort[0].tracking.strategy
    if mode == "schedule_gap":
        plan = r.d.comparison.model_copy(
            update={"expected_scans": r.d.comparison.expected_scans[1:]}
        )
        with pytest.raises(Conflict, match="bar_schedule_incomplete"):
            r.d.model_copy(update={"comparison": plan}).check(l.trust, BUILD)
        return
    if mode == "prior_candle":
        old = value.reading.reports[0]
        bad = old.model_copy(update={"cutoff_ms": old.bar_ms - 14_400_000})
        value = value.model_copy(
            update={"reading": value.reading.model_copy(update={"reports": (bad,)})}
        )
    elif mode == "duplicate":
        with pytest.raises(ValueError, match="invalid_exit_trigger"):
            Frame.model_validate(frame.model_copy(update={"exit_strategies": (key,)}))
        return
    else:
        frame = frame.model_copy(
            update={
                "exit_strategies": (),
                "exit_sides": ()
                if mode == "missing"
                else ((key, "BTC", "short" if mode == "wrong_side" else "long"),),
            }
        )
        value = value.model_copy(
            update={"receipt": value.receipt.model_copy(update={"frame": frame})}
        )
    with pytest.raises(Conflict, match="observed_exit_mismatch|unexpected_scanner_bar"):
        f._check_observation(r.d, value)


@pytest.mark.parametrize(
    "field",
    [
        "fees_per_unit",
        "slip_per_unit",
        "cluster",
        "strategy_cap_usd",
        "stage_fraction",
        "full_units",
        "worst_price",
        "liquidity_units",
        "expires_ms",
        "stage",
    ],
)
def test_recorded_inputs_cannot_rewrite_order_terms(
    recording: tuple, field: str
) -> None:
    l, r = recording
    value = obs(l, r.d, 0)
    frame = value.receipt.frame
    i = frame.batch.intents[0]
    old = getattr(i, field)
    new = "other" if isinstance(old, str) else old + 1
    if field == "stage_fraction":
        new = D(".75")
    changed = i.model_copy(update={field: new})
    batch = frame.batch.model_copy(update={"intents": (changed,)})
    receipt = value.receipt.model_copy(
        update={"frame": frame.model_copy(update={"batch": batch})}
    )
    with pytest.raises(Conflict, match="observed_signal_changed"):
        f._check_observation(r.d, value.model_copy(update={"receipt": receipt}))


def test_sensor_cannot_choose_the_kernel_or_discard_the_benchmark(
    recording: tuple,
) -> None:
    l, r = recording
    reading, x = sources(l, r.d, 0)
    with pytest.raises(Conflict, match="observation_sources_incomplete"):
        f.assemble(r.d, reading, x.model_copy(update={"incumbent": {}}))
    with pytest.raises(Conflict, match="measurement_scope_changed"):
        f.assemble(r.d, reading, x.model_copy(update={"trial_id": identity("other")}))
    size = x.incumbent["example"]
    delayed = size.model_copy(update={"first_quote": x.snapshot.markets[0].quote})
    with pytest.raises(Conflict, match="measured_order_incomplete"):
        f.assemble(
            r.d, reading, x.model_copy(update={"incumbent": {"example": delayed}})
        )
    bad = x.snapshot.markets[0].model_copy(update={"tick": D("1")})
    snap = x.snapshot.model_copy(update={"markets": (bad,)})
    with pytest.raises(Conflict, match="observed_market_changed"):
        f.assemble(r.d, reading, x.model_copy(update={"snapshot": snap}))


def two_scans(recording: tuple) -> tuple:
    from forven.portfolio import replay

    l, r = recording
    p = r.d.comparison
    frames = tuple(obs(l, r.d, k).receipt.frame for k in range(2))
    tape = f.Replay.model_validate(
        {
            **p.model_dump(exclude={"initial", "policy"}),
            "provenance": "prospective",
            "frames": frames,
        }
    )
    s = replay.Simulator(tape, "pool")
    s.step(frames[0])
    assert len(s.positions) == 1
    return s, frames[1]


@pytest.mark.parametrize("trigger,mark", [("stop", "94900"), ("target", "121000")])
def test_first_watch_trigger_survives_an_intrabar_recovery(
    recording: tuple, trigger: str, mark: str
) -> None:
    s, frame = two_scans(recording)
    span = frame.watch[0]
    entry = s.positions[0]
    expected_funding = entry.units * D(99000) * D(".00015")
    point = span.model_copy(
        update={
            "funding": span.funding.model_copy(
                update={"rate": D(".00015"), "oracle": D(99000)}
            ),
            "mark": D(mark),
            "quote": _quote(span.end_ms - 2, D(mark)),
        }
    )
    s.step(frame.model_copy(update={"watch": (point, *frame.watch[1:])}))
    assert not s.positions and dict(s.exit_reasons) == {trigger: 1}
    assert s.funding == expected_funding
    assert s.longest == span.end_ms - entry.opened
    assert bool(s.cash < s.start) == (trigger == "stop")
    assert not s.gaps and not s.incidents


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "wrong_end",
        "old",
        "undocumented_trigger",
        "future_quote",
        "no_funding",
        "no_book",
    ],
)
def test_unproven_path_never_scores_as_safe(recording: tuple, case: str) -> None:
    s, frame = two_scans(recording)
    start = frame.watch[0]
    if case in ("future_quote", "no_funding"):
        delta = (
            {"quote": _quote(start.end_ms + 1, D(100000))}
            if case == "future_quote"
            else {"funding": None}
        )
        with pytest.raises(ValueError, match="invalid_watch_interval"):
            pool_path.Span.model_validate(start.model_copy(update=delta))
        return
    events = list(frame.watch)
    if case == "missing":
        events.pop(1)
    elif case == "wrong_end":
        events.pop()
    elif case == "old":
        events[0] = start.model_copy(update={"max_gap_ms": 1001})
    elif case == "no_book":
        events[0] = start.model_copy(update={"mark": D(93000)})
    else:
        events[0] = start.model_copy(
            update={"low": pool_path.Point(at_ms=start.since_ms + 200, mark=D(94000))}
        )
    changed = frame.model_copy(update={"watch": tuple(events)})
    if case == "no_book":
        s.step(changed)
        assert s.incidents["protection_delayed"]
    else:
        with pytest.raises(ValueError, match="watch_|intrabar_trigger"):
            s.step(changed)
