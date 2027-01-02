"""Network ceilings must agree at settings readback, entry checks and equity latches."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from forven.db import get_db, kv_get, kv_set
from forven.exchange import hyperliquid, risk
from forven.routers.status import get_risk
from forven.routers.system import get_settings, put_settings_section


@pytest.mark.parametrize(
    ("testnet", "saved", "drawdown", "daily"),
    [
        pytest.param(False, {}, 20, 6, id="fresh-mainnet"),
        pytest.param(True, {}, 25, 8, id="fresh-testnet"),
        pytest.param(False, {"max_drawdown_pct": 30, "max_daily_loss_pct": 10}, 20, 6, id="loose-mainnet"),
        pytest.param(True, {"max_drawdown_pct": 30, "max_daily_loss_pct": 10}, 25, 8, id="loose-testnet"),
        pytest.param(False, {"max_drawdown_pct": 5, "max_daily_loss_pct": 3}, 5, 3, id="tight-mainnet"),
        pytest.param(True, {"max_drawdown_pct": 10, "max_daily_loss_pct": 5}, 10, 5, id="tight-testnet"),
        pytest.param(True, {"max_drawdown_pct": 30, "max_daily_loss_pct": 2}, 25, 2, id="seeded-testnet"),
        pytest.param(True, {"max_drawdown_pct": 15, "max_daily_loss_pct": 12}, 15, 8, id="tight-drawdown"),
        pytest.param(True, {"max_daily_loss": 900, "initial_capital": 10_000}, 25, 8, id="legacy-usd-capped"),
        pytest.param(True, {"max_daily_loss": 300, "initial_capital": 10_000}, 25, 3, id="legacy-usd-tight"),
    ],
)
def test_effective_network_limits_preserve_stored_values(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, testnet: bool, saved: dict[str, int],
    drawdown: int, daily: int,
) -> None:
    monkeypatch.setattr(hyperliquid, "resolve_configured_testnet", lambda: testnet)
    if saved:
        kv_set("forven:settings", saved)
    settings = get_settings()
    applied = get_risk()["limits"]
    assert applied["max_drawdown"] == pytest.approx(drawdown / 100)
    assert applied["daily_loss_limit"] == pytest.approx(daily / 100)
    assert settings["risk_effective"]["on_mainnet"] is not testnet
    locks = settings["risk_effective"]["locked"]
    for field, effective in (("max_drawdown_pct", drawdown), ("max_daily_loss_pct", daily)):
        if field in saved:
            assert settings[field] == saved[field]
        if settings[field] == effective:
            assert field not in locks
        else:
            assert locks[field]["effective"] == effective
            assert ("testnet" if testnet else "mainnet") in locks[field]["reason"].lower()
    assert kv_get("forven:settings", {}) == saved


def test_saved_limits_follow_network_switch_without_overwriting_operator_input(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    testnet = True
    monkeypatch.setattr(hyperliquid, "resolve_configured_testnet", lambda: testnet)
    put_settings_section("risk", {"max_drawdown_pct": 30, "max_daily_loss_pct": 12})
    stored = kv_get("forven:settings")
    for testnet, drawdown, daily in ((True, 25, 8), (False, 20, 6), (True, 25, 8)):
        settings = get_settings()
        assert settings["max_drawdown_pct"] == 30
        assert settings["max_daily_loss_pct"] == 12
        locked = settings["risk_effective"]["locked"]
        assert locked["max_drawdown_pct"]["effective"] == drawdown
        assert locked["max_daily_loss_pct"]["effective"] == daily
        assert kv_get("forven:settings") == stored
    put_settings_section("risk", {"max_drawdown_pct": 10, "max_daily_loss_pct": 5})
    locked = get_settings()["risk_effective"]["locked"]
    assert not {"max_drawdown_pct", "max_daily_loss_pct"} & locked.keys()
    applied = get_risk()["limits"]
    assert applied["max_drawdown"] == pytest.approx(0.10)
    assert applied["daily_loss_limit"] == pytest.approx(0.05)


@pytest.mark.parametrize(
    ("testnet", "saved", "drawdown", "daily"),
    [
        pytest.param(False, (30, 10), 20, 6, id="mainnet-cap"),
        pytest.param(True, (30, 10), 25, 8, id="testnet-cap"),
        pytest.param(False, (5, 3), 5, 3, id="earlier-mainnet"),
        pytest.param(True, (10, 5), 10, 5, id="earlier-testnet"),
    ],
)
@pytest.mark.parametrize("kind", ["kill_switch", "daily_halt"])
def test_network_boundary_needs_independent_samples_and_resets_at_the_correct_time(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, testnet: bool, saved: tuple[int, int],
    drawdown: int, daily: int, kind: str,
) -> None:
    """Use real sample validation, independent tick spacing and a synthetic local position."""
    monkeypatch.setattr(hyperliquid, "resolve_configured_testnet", lambda: testnet)
    kv_set("forven:settings", {"max_drawdown_pct": saved[0], "max_daily_loss_pct": saved[1]})
    now = datetime(2026, 9, 21, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(risk, "get_now", lambda: now)
    monkeypatch.setattr(risk, "get_today", lambda: now.date())
    with get_db() as conn:
        conn.execute(
            """INSERT INTO trades(id, strategy, strategy_id, asset, direction, entry_price,
               size, status, execution_type, opened_at)
               VALUES ('T1','S1','S1','BTC','long',50000,0.1,'OPEN','live',?)""",
            (now.isoformat(),),
        )
    assert risk._open_live_notional_usd() == 5_000

    def sample(equity: float, *, seconds: int = 30, degraded: bool = False) -> dict:
        nonlocal now
        now += timedelta(seconds=seconds)
        result = risk.update_equity(equity, source="exchange", degraded=degraded)
        assert not result.get("rejected")
        return result

    sample(10_000)
    persistent = kind == "kill_switch"
    if persistent:
        # Start the next day near the peak-relative threshold to isolate drawdown
        # from the daily loss, whose denominator is the new day's opening equity.
        now += timedelta(days=1)
    boundary = 10_000 - (drawdown if persistent else daily) * 100
    for _ in range(3):
        assert sample(boundary + 1)["action"] is None
    assert risk.is_trading_allowed()[0]
    streak = f"{kind}_breach_streak"
    assert sample(boundary)["action"] is None
    assert kv_get("risk_state")[streak] == 1
    assert sample(boundary, seconds=1)["action"] is None
    assert sample(boundary, degraded=True)["action"] is None
    assert kv_get("risk_state")[streak] == 1
    assert sample(boundary)["action"] is None
    assert kv_get("risk_state")[streak] == 2
    triggered = sample(boundary - 1)
    assert triggered["action"] == kind
    assert triggered["kill_switch"] is persistent
    assert triggered["daily_halt"] is not persistent
    assert not risk.is_trading_allowed()[0]
    assert not risk.can_open("ETH", "long", "S2", execution_type="live", enforce_risk_caps=False)[0]
    assert risk.can_open("ETH", "long", "S2", execution_type="paper", enforce_risk_caps=False)[0]
    assert sample(boundary + 1)["action"] is None
    assert not risk.is_trading_allowed()[0]
    now += timedelta(days=1)
    rolled = sample(boundary + 1)
    assert rolled["daily_halt"] is False
    assert rolled["kill_switch"] is persistent
    assert risk.is_trading_allowed()[0] is not persistent
    if persistent:
        risk.reset_kill_switch()
        assert risk.is_trading_allowed()[0]
        assert kv_get("risk_state")["high_water_mark"] == boundary + 1
        assert kv_get("daily_risk")["start_equity"] == boundary + 1
        for _ in range(3):
            assert sample(boundary + 1)["action"] is None
