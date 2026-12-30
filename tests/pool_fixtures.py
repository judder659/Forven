"""Public synthetic contract fixtures for the isolated execution tests."""

from decimal import Decimal as D
from typing import Any

from forven.portfolio.examples import T, account, batch, intent, policy
from forven.portfolio.models import Batch, Market, Quote
from forven.portfolio.pool_models import Limits, Route, Settings, Terms
from forven.portfolio.profiles import Contract, PositionRules


def make_batch(
    *,
    equity: str = "1000",
    price: str = "100000",
    decimals: int = 5,
    signals: tuple[tuple[str, str, str], ...] = (("S1", "BTC", "long"),),
    mode: str = "fraction",
    stage: str = "normal",
    risk: str = ".01",
    fixed: str = "20",
    leverage: int = 1,
    market_leverage: int = 1,
    cap: str = ".025",
    terms: dict[str, Any] | None = None,
    changes: dict[str, Any] | None = None,
    account_changes: dict[str, Any] | None = None,
) -> tuple[Batch, Settings]:
    p, e = D(price), D(equity)
    mkts = []
    routes = []
    reqs = {}
    entries = []
    for name, asset, side in signals:
        sign = 1 if side == "long" else -1
        if asset not in {m.asset for m in mkts}:
            mkts.append(
                Market(
                    asset=asset,
                    mark=p,
                    step=D(1).scaleb(-decimals),
                    tick="0.1",
                    minimum_usd=10,
                    upper_price=p * D("1.02"),
                    coin_leverage=market_leverage,
                    revision="v1",
                    at_ms=T - 1,
                    quote=Quote(
                        at_ms=T - 1,
                        received_ms=T - 1,
                        bid=p * D(".9999"),
                        ask=p * D("1.0001"),
                        bid_units=10000,
                        ask_units=10000,
                    ),
                )
            )
            routes.append(
                Route(
                    asset=asset,
                    revision="v1",
                    size_decimals=decimals,
                    max_leverage=3,
                    max_notional=1000000,
                    maintenance=".04",
                    no_fill_move=".1",
                    protection_verified=True,
                    recovery_verified=True,
                    cross=True,
                    can_reopen=True,
                    partial_recovery=True,
                    reversal_verified=True,
                )
            )
        i = intent(
            name,
            **{
                "asset": asset,
                "side": side,
                "stop": p * (1 - sign * D(".05")),
                "target": p * (1 + sign * D(".2")),
                "leverage": leverage,
                "sizing_mode": mode,
                "fees_per_unit": p * D(".001"),
                "verified_costs": True,
                "stage": "graduated" if stage == "normal" else "probation",
                "strategy_cap_usd": 100000,
                "stage_fraction": 1 if stage == "normal" else ".25",
                "first_quote": Quote(
                    at_ms=T - 25,
                    received_ms=T - 20,
                    bid=p * D(".9999"),
                    ask=p * D("1.0001"),
                    bid_units=1000,
                    ask_units=1000,
                ),
                **(changes or {}),
            },
        )
        entries.append(i)
        c = Contract(
            strategy_id=name,
            result_revision=i.result_revision,
            known_ms=T - 45 * 86_400_000,
            mode=mode,
            risk_per_trade=risk if mode in ("fraction", "atr") else None,
            fixed_size=fixed if mode == "fixed" else None,
            atr_stop_multiplier=2 if mode == "atr" else None,
            kelly_multiplier=".5" if mode == "kelly" else None,
            kelly_lookback=5 if mode == "kelly" else None,
            position_rules=PositionRules(
                cooldown_ms=0,
                max_holding_ms=None,
                exit_on_opposite=True,
                reenter_on_exit=False,
            ),
        )
        reqs[i.intent_id] = Terms(
            **{
                "contract": c,
                "reference": p,
                "stage": stage,
                "tiers": (".25", ".50", ".75"),
                "tested_equity": e,
                **(terms or {}),
            }
        )
    s = account(
        **{
            "markets": tuple(sorted(mkts, key=lambda m: m.asset)),
            "equity_usd": e,
            "start_usd": e,
            "high_water_usd": e,
            "daily_floor_usd": e * D(".97"),
            "drawdown_floor_usd": e * D(".95"),
            **(account_changes or {}),
        }
    )
    pcy = policy(
        per_order_usd=e * D(".01"),
        total_usd=e * D(".05"),
        margin_usd=e * D(".8"),
        gross_usd=2 * e,
        signed_asset_usd=e * D("1.5"),
        stress_usd=e * D(".05"),
        gap_fraction=".005",
        require_slots=False,
        pools=(),
    )
    return batch(*entries, snapshot=s, policy=pcy), Settings(
        limits=Limits(revision="r8", total=cap), routes=tuple(routes), requests=reqs
    )
