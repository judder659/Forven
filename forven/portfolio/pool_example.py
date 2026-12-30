"""Small reproducible simulation for the operator's offline sizing preview."""

from __future__ import annotations

from decimal import Decimal as D
from typing import Literal

from forven.portfolio.examples import T, account, batch, intent, policy
from forven.portfolio.history import DAY, Arrival, Frame, Replay, Standards
from forven.portfolio.models import Batch, Market, Member, Quote, identity
from forven.portfolio.pool_models import (
    Limits,
    Preference,
    Pressure,
    Route,
    Settings,
    Terms,
)
from forven.portfolio.pool_study import SignalFact, Study, Template
from forven.portfolio.profiles import Contract, PositionRules
from forven.portfolio.snapshot import seal


def _quote(at: int, price: D) -> Quote:
    return Quote(
        at_ms=at,
        received_ms=at,
        bid=price - 1,
        ask=price + 1,
        bid_units=10,
        ask_units=10,
    )


def example(
    equity: D = D(1000),
    fraction: D = D(".20"),
    *,
    side: Literal["long", "short"] = "long",
    at: int = T,
    price: D = D(100000),
    limits: Limits | None = None,
) -> tuple[Batch, Settings]:
    asset = "BTC"
    market = Market(
        asset=asset,
        mark=price,
        step=".00001",
        tick="1",
        minimum_usd=10,
        upper_price=price * D("1.02"),
        coin_leverage=1,
        revision="fixture",
        at_ms=at - 2,
        quote=_quote(at - 1, price),
    )
    route = Route(
        asset=asset,
        revision="fixture",
        size_decimals=5,
        max_leverage=3,
        max_notional=1_000_000,
        maintenance=".04",
        no_fill_move=".10",
        protection_verified=True,
        recovery_verified=True,
        cross=True,
        can_reopen=True,
        partial_recovery=True,
        reversal_verified=True,
    )
    signal = intent(
        "example",
        asset=asset,
        side=side,
        stop=price * (D(".95") if side == "long" else D("1.05")),
        target=price * (D("1.2") if side == "long" else D(".8")),
        stage="probation",
        stage_fraction=".25",
        known_ms=at - 20,
        bar_ms=at - 100,
        cutoff_ms=at - 100,
        expires_ms=at + 5000,
        metadata_revision="fixture",
        first_quote=_quote(at - 25, price),
        fees_per_unit=price * D(".001"),
        leverage=1,
        verified_costs=True,
        full_units="0.0003",
        full_risk_usd=2,
        reference_usd=150,
        worst_price=price * (D("1.02") if side == "long" else D(".98")),
        strategy_cap_usd=100000,
        legacy_units="0",
        legacy_reference_usd=40,
        legacy_risk_usd=1,
    )
    contract = Contract(
        strategy_id=signal.strategy_id,
        result_revision=signal.result_revision,
        mode="fraction",
        risk_per_trade=fraction * D(".05"),
        known_ms=T - DAY * 60,
        position_rules=PositionRules(
            cooldown_ms=0,
            max_holding_ms=DAY,
            exit_on_opposite=True,
            reenter_on_exit=False,
        ),
    )
    row = Terms(
        contract=contract,
        reference=price,
        tiers=(".25", ".5", ".75"),
        stage="select",
        tested_equity=equity,
    )
    snap = account(
        as_of_ms=at,
        equity_usd=equity,
        start_usd=equity,
        high_water_usd=equity,
        daily_floor_usd=equity * D(".97"),
        drawdown_floor_usd=equity * D(".95"),
        markets=(market,),
        sources=tuple(
            s.model_copy(update={"as_of_ms": at - 10, "received_ms": at - 1})
            for s in account().sources
        ),
    )
    pol = policy(
        revision="study-only",
        reference_usd=equity,
        reference_fraction=1,
        per_order_usd=equity * D(".01"),
        total_usd=equity * D(".05"),
        margin_usd=equity * D(".80"),
        gross_usd=2 * equity,
        signed_asset_usd=equity * D("1.5"),
        stress_usd=equity * D(".05"),
        gap_fraction=".005",
        require_slots=False,
        pools=(),
        expires_ms=T + 365 * DAY,
    )
    b = batch(signal, snapshot=snap, policy=pol, deadline_ms=at + 2500)
    return b, Settings(
        limits=limits or Limits(revision="study-only"),
        routes=(route,),
        requests={signal.intent_id: row},
    )


def rehearsal(days: int = 4) -> Replay:
    """One contract, an observed zero-size incumbent and alternating opens and closes."""
    frames = []
    first, settings = example()
    terms = next(iter(settings.requests.values()))
    fingerprint = identity(terms.contract, "synthetic")
    template = Template(
        strategy="example",
        result="result-1",
        asset="BTC",
        fingerprint=fingerprint,
        known_ms=terms.contract.known_ms,
        tiers=terms.tiers,
        stage="select",
        tested_equity=terms.tested_equity,
    )
    for day in range(days):
        at = T + day * DAY
        b, _ = example(at=at)
        signal = b.intents[0]
        arrival = Arrival(
            asset="BTC",
            quote=_quote(at + 20, D(100000)),
            horizon=_quote(at + 400, D(100000)),
            markout=_quote(at + 400, D(100000)),
        )
        raw = SignalFact(
            intent=signal.intent_id,
            available_ms=signal.known_ms,
            reference=100000,
            fingerprint=fingerprint,
            protected_ms=at + 30,
        )
        frames.append(
            Frame(
                batch=b,
                regime="test",
                entries=(arrival,),
                pool_signals=(raw,),
                funding_complete=True,
            )
        )
        end = at + 5_000
        close, _ = example(at=end, price=D(102000))
        empty = seal(
            mode="shadow",
            run_id="example",
            snapshot=close.snapshot,
            policy=close.policy,
            expected=("example",),
            members=(Member(strategy_id="example", outcome="no_signal"),),
            intents=(),
            deadline_ms=end + 2500,
        )
        frames.append(
            Frame(
                batch=empty,
                regime="test",
                entries=(),
                exit_strategies=("example",),
                funding_complete=True,
            )
        )
    study = Study(
        revision="study-only",
        limits=settings.limits,
        routes=settings.routes,
        templates=(template,),
        min_families=1,
        protection_ms=10_000,
        cash_comparison=True,
        minimum_balance=1000,
        maximum_balance=1000,
        cohort="synthetic",
        source_manifest="example",
    )
    standards = Standards(
        declared_ms=T - 5000,
        development_end_ms=T - DAY,
        evaluation_ms=T,
        end_ms=T + (days - 1) * DAY + 6000,
        primary="pool",
        benchmark="strict",
        min_daily_gain_usd=".01",
        operating_cost_usd_per_day=".01",
        block_days=1,
        min_blocks=20,
        min_regimes=1,
        min_participation=".10",
        max_drawdown=".05",
        max_tail_loss_usd=10,
        max_p95_latency_ms=400,
        max_shortfall_bps=30,
        horizon_after_decision_ms=400,
        markout_after_arrival_ms=380,
        benchmark_tolerance_ms=5,
        comparisons=2,
        rationale="example-only",
    )
    return Replay(
        mode="shadow",
        provenance="synthetic",
        frames=tuple(frames),
        fee_bps=4,
        adverse_fee_bps=9,
        exit_slippage_bps=1,
        late_ms=500,
        standards=standards,
        profiles=(terms.contract,),
        expected_scans=tuple(f.batch.snapshot.as_of_ms for f in frames),
        pool=study,
    )


def preference(cap: str = "3") -> Preference:
    return Preference(
        strategy="slow",
        result="result-1",
        asset="BTC",
        starts_ms=T,
        expires_ms=T + 3 * DAY + 1000,
        cap_usd=cap,
        release="first_signal_or_expiry",
        daily_idle_rate=".01",
        pressure=tuple(
            Pressure(
                strategy="slow",
                result="result-1",
                reason="pool_stress",
                at_ms=T - n * DAY,
                signal=f"previous{n}",
                required=3,
                available=1,
            )
            for n in (4, 7)
        ),
    )


def reservation_example(cap: str = "3", *, beneficiary: bool = True) -> Replay:
    """Two profitable prior closes and one overlapping trade compete with the slow leg."""
    tape = rehearsal()
    profile = tape.profiles[0]
    rules = profile.position_rules.model_copy(update={"max_holding_ms": 2 * DAY})
    profile = profile.model_copy(update={"position_rules": rules})
    t = tape.pool.templates[0]
    alt = t.model_copy(
        update={"strategy": "slow", "fingerprint": "slow-frozen", "stage": "normal"}
    )
    frames = []
    for n, f in enumerate(tape.frames):
        b = f.batch
        who = "slow" if n == 6 and beneficiary else "example"
        entries = tuple(i.model_copy(update={"strategy_id": who}) for i in b.intents)
        facts = tuple(
            item.model_copy(
                update={
                    "intent": i.intent_id,
                    "fingerprint": alt.fingerprint if who == "slow" else t.fingerprint,
                }
            )
            for i, item in zip(entries, f.pool_signals, strict=True)
        )
        rows = tuple(
            Member(
                strategy_id=k,
                outcome="candidates" if entries and k == who else "no_signal",
            )
            for k in ("example", "slow")
        )
        batch = seal(
            mode=b.mode,
            run_id=b.run_id,
            snapshot=b.snapshot,
            policy=b.policy,
            expected=("example", "slow"),
            members=rows,
            intents=entries,
            deadline_ms=b.deadline_ms,
        )
        frames.append(
            f.model_copy(
                update={
                    "batch": batch,
                    "pool_signals": facts,
                    "opening_prices": {"BTC": D(100000)} if n == 6 else {},
                    "exit_strategies": ()
                    if n == 5
                    else ("example", "slow")
                    if n == 7
                    else f.exit_strategies,
                }
            )
        )
    study = tape.pool.model_copy(
        update={
            "templates": (t, alt),
            "reservation": preference(cap),
            "limits": tape.pool.limits.model_copy(update={"total": D(".005")}),
        }
    )
    return Replay.model_validate(
        tape.model_copy(
            update={
                "frames": tuple(frames),
                "pool": study,
                "profiles": (
                    profile,
                    profile.model_copy(update={"strategy_id": "slow"}),
                ),
                "standards": tape.standards.model_copy(update={"comparisons": 3}),
            }
        )
    )


def competition(
    equity: D,
    fraction: D,
    side: Literal["long", "short"],
    limits: Limits,
    *,
    graduated: bool,
    one_coin: bool,
) -> tuple[Batch, Settings]:
    """Sixty otherwise identical signals in a fresh synthetic account. No reserved slots."""
    base, settings = example(equity, fraction, side=side, limits=limits)
    (first,) = base.intents
    original = settings.requests[first.intent_id]
    names = tuple(f"idea{index:02d}" for index in range(1, 61))
    signals = []
    requests = {}
    markets = {}
    routes = {}
    for name in names:
        coin = "BTC" if one_coin else "C" + name[-2:]
        order = first.model_copy(
            update={
                "strategy_id": name,
                "asset": coin,
                "stage": "graduated" if graduated else "probation",
                "stage_fraction": D(1) if graduated else D(".25"),
            }
        )
        markets[coin] = base.snapshot.markets[0].model_copy(update={"asset": coin})
        routes[coin] = settings.routes[0].model_copy(update={"asset": coin})
        requests[order.intent_id] = original.model_copy(
            update={
                "stage": "normal" if graduated else "select",
                "contract": original.contract.model_copy(update={"strategy_id": name}),
            }
        )
        signals.append(order)
    batch = seal(
        mode=base.mode,
        run_id="simultaneous-signals",
        policy=base.policy,
        snapshot=base.snapshot.model_copy(update={"markets": tuple(markets.values())}),
        intents=signals,
        expected=names,
        members=tuple(Member(strategy_id=name, outcome="candidates") for name in names),
        deadline_ms=base.deadline_ms,
    )
    return batch, Settings(
        limits=limits, routes=tuple(routes.values()), requests=requests
    )
