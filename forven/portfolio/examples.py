"""Synthetic, credential-free portfolio evidence. No defaults for a live policy."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from forven.portfolio.history import Replay
from forven.portfolio.models import (
    Batch,
    EntryIntent,
    Market,
    Member,
    PolicySnapshot,
    Pool,
    PortfolioSnapshot,
    Quote,
    Scope,
    Source,
)
from forven.portfolio.snapshot import REQUIRED_SOURCES, seal

T = 1_800_000_000_000
SCOPE = Scope(profile="fixture", wallet="demo", network="simulation", book="main")


def markets() -> tuple[Market, ...]:
    return tuple(
        Market(
            asset=asset,
            mark=mark,
            step=step,
            tick=tick,
            upper_price=upper,
            minimum_usd=10,
            coin_leverage=1,
            revision="v1",
            at_ms=T - 1,
            quote=Quote(
                at_ms=T - 2,
                received_ms=T - 1,
                bid=mark,
                ask=Decimal(str(mark)) + Decimal(str(tick)),
                bid_units=1000,
                ask_units=1000,
            ),
        )
        for asset, mark, step, tick, upper in (
            ("NEAR", 2, ".1", ".01", "2.04"),
            ("DOGE", ".1", 1, ".001", ".102"),
            ("ETH", 2000, ".001", ".1", 2040),
        )
    )


def account(**kwargs: Any) -> PortfolioSnapshot:
    return PortfolioSnapshot(
        **{
            "scope": SCOPE,
            "as_of_ms": T,
            "generation": 1,
            "equity_usd": 1000,
            "start_usd": 1000,
            "high_water_usd": 1000,
            "daily_floor_usd": 970,
            "drawdown_floor_usd": 950,
            "halted": False,
            "reconciled": True,
            "exits_verified": True,
            "correlation_known": False,
            "sources": tuple(
                Source(name=name, revision="v1", as_of_ms=T - 10, received_ms=T - 1)
                for name in sorted(REQUIRED_SOURCES)
            ),
            "markets": markets(),
            "positions": (),
            "exposures": (),
            "free_slots": 5,
            **kwargs,
        }
    )


def policy(**kwargs: Any) -> PolicySnapshot:
    return PolicySnapshot(
        **{
            "revision": "r1",
            "scope": SCOPE,
            "effective_ms": T - 5000,
            "expires_ms": T + 100000,
            "max_age_ms": 1000,
            "approval": "synthetic",
            "reference_usd": 400,
            "reference_fraction": ".5",
            "per_order_usd": 10,
            "total_usd": 50,
            "margin_usd": 500,
            "gross_usd": 1000,
            "signed_asset_usd": 500,
            "stress_usd": 100,
            "gap_fraction": ".01",
            "watcher_fraction": ".2",
            "pools": (Pool(dimension="asset", value="DOGE", limit_usd=".9"),),
            "gross_fallback": True,
            "require_slots": True,
            "cost_revision": "c1",
            **kwargs,
        }
    )


def intent(name: str, **kwargs: Any) -> EntryIntent:
    asset, worst, stop, cost, risk, units = {
        "A17": ("NEAR", "1.96", "2.18", ".004", "3.2", 40),
        "B04": ("ETH", 2040, 1950, 4, "1.88", ".2"),
    }.get(name, ("DOGE", ".098", ".105", ".0002", 4, 1000))
    return EntryIntent(
        **{
            "scope": SCOPE,
            "source": "scanner",
            "strategy_id": name,
            "result_revision": "result-1",
            "asset": asset,
            "timeframe": "4h",
            "side": "long" if name == "B04" else "short",
            "family": "pullback",
            "cluster": "alts",
            "stage": "graduated" if name == "B04" else "probation",
            "bar_ms": T - 100,
            "known_ms": T - (10 if name == "A31" else 20),
            "cutoff_ms": T - 100,
            "expires_ms": T + 5000,
            "sizing_mode": "fraction",
            "reference_usd": 320,
            "full_units": units,
            "full_risk_usd": risk,
            "stage_fraction": 1 if name == "B04" else ".25",
            "strategy_cap_usd": 400,
            "liquidity_units": 5000,
            "leverage": 1,
            "worst_price": worst,
            "stop": stop,
            "fees_per_unit": cost,
            "slip_per_unit": 0,
            "funding_per_unit": 0,
            "metadata_revision": "v1",
            "cost_revision": "c1",
            **kwargs,
        }
    )


def batch(*signals: EntryIntent, **kwargs: Any) -> Batch:
    signals = signals or tuple(intent(name) for name in ("A17", "A23", "A31", "B04"))
    roster = sorted({s.strategy_id for s in signals})
    return seal(
        **{
            "mode": "shadow",
            "run_id": "test",
            "snapshot": account(),
            "policy": policy(),
            "expected": roster,
            "members": tuple(
                Member(
                    strategy_id=k,
                    source=next(s.source for s in signals if s.strategy_id == k),
                    outcome="candidates",
                )
                for k in roster
            ),
            "intents": signals,
            "deadline_ms": T + 2500,
            **kwargs,
        }
    )


def rehearsal() -> "Replay":
    """Four short synthetic sessions. These are test cases, never forward evidence."""
    from forven.portfolio.history import DAY, Arrival, Frame, Standards
    from forven.portfolio.profiles import Contract, PositionRules
    from forven.portfolio.retired import MinimumBasis

    frames = []
    base = policy(effective_ms=T - 10000, expires_ms=T + 5 * DAY)
    for day in range(4):
        for phase in range(3):
            at = T + day * DAY + phase * 4 * 3_600_000
            moves = (1, -1, -1, 1)
            observations = []
            arrivals = []
            for m in markets():
                hit = moves[day] * phase
                mark = m.mark + m.tick * (
                    hit if m.asset == "DOGE" else hit * 100 if m.asset == "ETH" else 0
                )
                # One tick of spread, including both sides of a simulated exit.
                buyer = (m.asset == "ETH") == (phase == 0)
                quote = Quote(
                    at_ms=at - 2,
                    received_ms=at - 1,
                    bid=mark - m.tick if buyer else mark,
                    ask=mark if buyer else mark + m.tick,
                    bid_units=1000,
                    ask_units=1000,
                )
                observations.append(
                    m.model_copy(update={"at_ms": at - 1, "mark": mark, "quote": quote})
                )
                if not phase:
                    bid = mark - m.tick if buyer or day % 2 == 0 else mark
                    arriving = quote.model_copy(
                        update={
                            "at_ms": at + 15,
                            "received_ms": at + 20,
                            "bid": bid,
                            "bid_units": Decimal(80 if day == 0 else 1000),
                        }
                    )
                    end = quote.model_copy(
                        update={"at_ms": at + 400, "received_ms": at + 410}
                    )
                    arrivals.append(
                        Arrival(asset=m.asset, quote=arriving, horizon=end, markout=end)
                    )
            snapshot = account(
                as_of_ms=at,
                generation=len(frames) + 1,
                markets=tuple(observations),
                sources=tuple(
                    Source(
                        name=name, revision="v1", as_of_ms=at - 10, received_ms=at - 1
                    )
                    for name in sorted(REQUIRED_SOURCES)
                ),
            )
            roster = ("A17", "A23", "A31", "B04")
            signals = []
            for name in roster:
                original = intent(name)
                if not phase:
                    signals.append(
                        intent(
                            name,
                            bar_ms=at - 100,
                            known_ms=at - (10 if name == "A31" else 20),
                            cutoff_ms=at - 100,
                            expires_ms=at + 5000,
                            legacy_units=original.full_units * Decimal(".4"),
                            legacy_risk_usd=original.full_risk_usd * Decimal(".4"),
                            legacy_reference_usd=original.reference_usd * Decimal(".4"),
                            evidence_ms=at - 100,
                            verified_costs=True,
                            evidence_score=2 if name == "A31" else 1,
                            uncertainty=".5",
                            diversification=0,
                            first_quote=next(
                                m.quote
                                for m in observations
                                if m.asset == original.asset
                            ).model_copy(
                                update={"at_ms": at - 30, "received_ms": at - 25}
                            ),
                        )
                    )
            sealed = seal(
                mode="replay",
                run_id="example",
                snapshot=snapshot,
                policy=base,
                deadline_ms=at + 2500,
                expected=roster,
                members=tuple(
                    Member(
                        strategy_id=k, outcome="candidates" if signals else "no_signal"
                    )
                    for k in roster
                ),
                intents=signals,
            )
            frames.append(
                Frame(
                    batch=sealed,
                    retired_minima=tuple(
                        MinimumBasis(
                            intent_id=i.intent_id,
                            sizing_price=next(
                                m.mark for m in observations if m.asset == i.asset
                            ),
                            risk_cap_usd=10,
                        )
                        for i in signals
                        if i.stage == "probation"
                    ),
                    regime="range" if day % 2 else "trend",
                    entries=tuple(arrivals),
                    exit_strategies=roster if phase == 2 else (),
                    funding=(("ETH", Decimal("0.0001")),) if phase == 1 else (),
                    funding_complete=True,
                )
            )
    return Replay(
        frames=tuple(frames),
        provenance="synthetic",
        expected_scans=tuple(f.batch.snapshot.as_of_ms for f in frames),
        profiles=tuple(
            Contract(
                strategy_id=name,
                result_revision="result-1",
                mode="fraction",
                position_rules=PositionRules(
                    cooldown_ms=0,
                    max_holding_ms=None,
                    exit_on_opposite=False,
                    reenter_on_exit=False,
                ),
                risk_per_trade=intent(name).full_risk_usd / intent(name).reference_usd,
                known_ms=T - 10000,
            )
            for name in ("A17", "A23", "A31", "B04")
        ),
        fee_bps="4.5",
        adverse_fee_bps=9,
        exit_slippage_bps=1,
        late_ms=500,
        standards=Standards(
            declared_ms=T - 5000,
            development_end_ms=T - 20000,
            evaluation_ms=T,
            end_ms=frames[-1].batch.snapshot.as_of_ms + 1000,
            primary="constrained",
            benchmark="strict",
            min_daily_gain_usd=".02",
            operating_cost_usd_per_day=".01",
            block_days=1,
            min_blocks=20,
            min_regimes=3,
            min_participation=".05",
            max_drawdown=".05",
            max_tail_loss_usd=10,
            max_p95_latency_ms=400,
            max_shortfall_bps=30,
            horizon_after_decision_ms=400,
            markout_after_arrival_ms=380,
            benchmark_tolerance_ms=5,
            comparisons=5,
            rationale="synthetic-smoke-only",
        ),
    )
