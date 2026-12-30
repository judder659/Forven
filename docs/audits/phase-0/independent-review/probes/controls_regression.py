"""Phase 0 independent risk-control checks, using only disposable fixture settings."""

from __future__ import annotations

import socket
from typing import NoReturn

import pytest

from forven import api_core
from forven.db import kv_get, kv_set
from forven.exchange import hyperliquid, risk
from forven.routers.system import get_settings, put_settings_section


@pytest.fixture(autouse=True)
def deny_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def denied(*args: object, **kwargs: object) -> NoReturn:
        pytest.fail("Network use in a local settings regression")

    monkeypatch.setattr(socket.socket, "connect", denied)
    monkeypatch.setattr(socket.socket, "connect_ex", denied)
    monkeypatch.setattr(socket, "create_connection", denied)
    monkeypatch.setattr(socket, "getaddrinfo", denied)


@pytest.mark.parametrize("testnet", [False, True], ids=["mainnet", "testnet"])
@pytest.mark.parametrize("operation", ["read", "seed", "unrelated_save"])
@pytest.mark.parametrize("modern", [False, True], ids=["legacy_usd", "explicit_percent"])
def test_preserve_existing_risk_limits(
    forven_db: object,
    monkeypatch: pytest.MonkeyPatch,
    testnet: bool,
    operation: str,
    modern: bool,
) -> None:
    monkeypatch.setattr(hyperliquid, "resolve_configured_testnet", lambda: testnet)
    saved = {"initial_capital": 10_000, "max_daily_loss": 50, "max_position_size_pct": 0.25}
    if modern:
        saved.update(max_daily_loss_pct=0.5, max_risk_per_trade_pct=0.25)
    kv_set("forven:settings", saved)

    def enforced() -> tuple[float, float]:
        limits = risk._get_risk_limits()
        return (limits["daily_loss_limit"], limits["max_risk_per_trade"])

    before = enforced()
    assert before == pytest.approx((0.005, 0.0025))
    if operation == "seed":
        api_core.seed_default_research_settings()
        api_core.seed_default_research_settings()
    elif operation == "unrelated_save":
        put_settings_section("risk", {"cooldown_after_loss_hours": 4})
    else:
        get_settings()
        assert kv_get("forven:settings") == saved
    assert enforced() == pytest.approx(before)
