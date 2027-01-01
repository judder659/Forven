"""A MANUAL paper open/close fills at a FRESH direct price, not the cached daemon mid.

The cached mid's updated_at is the daemon's PUBLISH time, blind to a stale VALUE
(paper-backstamp-vs-live-fillnow), so a manual entry landed off the candle it opened on (below
the low). _fresh_manual_mark reads the venue directly at click time; it falls back to the cached
mid only when that read is unavailable and the cached mark is still current.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import forven.api_domains.paper_control as pc
import forven.market_data as md
from forven.price_snapshot import PRICE_MAX_AGE_SECONDS


def test_fresh_manual_mark_prefers_fresh_venue_read(monkeypatch):
    monkeypatch.setattr(md, "resolve_market_data_source", lambda: "binance")
    monkeypatch.setattr(md, "fetch_binance_prices", lambda coins: {"BTC": 58999.0})
    # cached mid is stale/different — must NOT be used when the fresh read works
    monkeypatch.setattr(pc, "kv_get", lambda *_: pytest.fail("cached a successful venue read"))
    assert pc._fresh_manual_mark({"symbol": "BTC"}) == 58999.0


def test_fresh_manual_mark_falls_back_to_cached_mid_on_venue_error(monkeypatch):
    def _boom(coins):
        raise RuntimeError("venue down")

    monkeypatch.setattr(md, "resolve_market_data_source", lambda: "binance")
    monkeypatch.setattr(md, "fetch_binance_prices", _boom)
    monkeypatch.setattr(pc, "kv_get", lambda *_: {"last_tick_ts": 100, "last_prices": {"BTC": 58500.0}})
    monkeypatch.setattr("forven.price_snapshot.time", SimpleNamespace(time=lambda: 101))
    assert pc._fresh_manual_mark({"symbol": "BTC"}) == 58500.0


def test_fresh_manual_mark_falls_back_when_asset_absent_from_read(monkeypatch):
    monkeypatch.setattr(md, "resolve_market_data_source", lambda: "binance")
    monkeypatch.setattr(md, "fetch_binance_prices", lambda coins: {"ETH": 1600.0})  # no BTC
    monkeypatch.setattr(pc, "kv_get", lambda *_: {"last_tick_ts": 100, "last_prices": {"BTC": 58500.0}})
    monkeypatch.setattr("forven.price_snapshot.time", SimpleNamespace(time=lambda: 101))
    assert pc._fresh_manual_mark({"symbol": "BTC/USDT"}) == 58500.0  # symbol normalizes to BTC


@pytest.mark.parametrize("stamp", [None, 100 - PRICE_MAX_AGE_SECONDS - 1, 101])
def test_manual_paper_open_refuses_untimed_stale_or_future_cache(monkeypatch, stamp):
    monkeypatch.setattr(md, "resolve_market_data_source", lambda: "binance")
    monkeypatch.setattr(md, "fetch_binance_prices", lambda coins: {})
    monkeypatch.setattr("forven.price_snapshot.time", SimpleNamespace(time=lambda: 100))
    monkeypatch.setattr(pc, "kv_get", lambda *_: {"last_tick_ts": stamp, "last_prices": {"BTC": 101}})
    monkeypatch.setattr(pc, "_resolve_action_session", lambda *_: {
        "id": "paper-session", "strategy_id": "S1", "symbol": "BTC/USDT",
        "current_price": 101, "position": None,
    })
    monkeypatch.setattr(pc, "_open_trade_db_safe", lambda **_: pytest.fail("booked an unverified simulated price"))
    with pytest.raises(HTTPException, match="Current market price unavailable") as caught:
        pc.open_manual_position("paper-session", "long", size=1)
    assert caught.value.status_code == 503
