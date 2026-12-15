"""Volume must be measured before admitting live exposure or demoting on thin markets."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from forven import live_liquidity, scanner
from forven.db import get_db
from forven.exchange import liquidity
from tests.test_sizing_handoff import _live_capture


@pytest.fixture
def market(monkeypatch: pytest.MonkeyPatch) -> dict:
    state = {"now": 1_000.0, "floor": 1_000_000.0, "ctx": {"dayNtlVlm": "2000000"}}
    monkeypatch.setattr(liquidity, "_load_settings", lambda: {"live_min_daily_volume_usd": state["floor"]})
    monkeypatch.setattr(liquidity, "_CTX_CACHE", {"at": 0.0, "by_asset": None})
    monkeypatch.setattr(live_liquidity, "_monotonic", lambda: state["now"])
    monkeypatch.setattr(live_liquidity, "_fetch_ctx", lambda asset: state["ctx"])
    return state


def _signal() -> str:
    return scanner._kernel_open_live_trade(
        "SIZE", {"asset": "ETH"}, SimpleNamespace(direction="long", entry_time="t"), sizing_equity=1000, leverage=1,
    )


@pytest.mark.parametrize("context", [
    None, {}, [], "offline", {"dayNtlVlm": None}, {"dayNtlVlm": False}, {"dayNtlVlm": True},
    {"dayNtlVlm": ""}, {"dayNtlVlm": "  "}, {"dayNtlVlm": []}, {"dayNtlVlm": "unknown"},
    {"dayNtlVlm": -1}, {"dayNtlVlm": "-0.0001"}, {"dayNtlVlm": "NaN"},
    {"dayNtlVlm": float("inf")}, {"dayNtlVlm": "-Infinity"}, {"dayNtlVlm": "1e500"},
    {"dayNtlVlm": "1e-500"}, {"dayNtlVlm": 10**400},
])
def test_unknown_volume_neither_opens_nor_demotes(
    forven_db: Path, market: dict, monkeypatch: pytest.MonkeyPatch, context: object,
) -> None:
    calls = _live_capture(monkeypatch, equity=1000)
    market["ctx"] = context
    monkeypatch.setattr(live_liquidity, "_fetch_ctx", lambda asset: market["ctx"])
    monkeypatch.setattr(scanner, "_kernel_entry_geometry", lambda *a: ({"entry_price": 100.0, "size_fraction": .1}, 100.0, False))
    demote = Mock(return_value="SKIPPED on measured volume")
    monkeypatch.setattr(live_liquidity, "handle_thin_coin", demote)
    assert live_liquidity.volume_floor("ETH") is None
    reply = _signal()
    assert reply.startswith("BLOCKED") and "volume" in reply and "unavailable" in reply
    assert not calls
    demote.assert_not_called()
    with get_db() as conn:
        assert conn.execute("SELECT count(*) FROM trades").fetchone()[0] == 0
        assert conn.execute("SELECT stage FROM strategies WHERE id='SIZE'").fetchone()[0] == "live_graduated"


@pytest.mark.parametrize("zero", [0, 0.0, "0", "0.000", "0e-8"])
def test_measured_zero_respects_the_actual_floor(
    forven_db: Path, market: dict, monkeypatch: pytest.MonkeyPatch, zero: object,
) -> None:
    market["ctx"] = {"dayNtlVlm": zero}
    monkeypatch.setattr(scanner, "_kernel_entry_geometry", lambda *a: ({"entry_price": 100.0}, 100.0, False))
    demote = Mock(return_value="SKIPPED on measured volume")
    monkeypatch.setattr(live_liquidity, "handle_thin_coin", demote)
    assert _signal() == "SKIPPED on measured volume"
    demote.assert_called_once_with("SIZE", "ETH", {"asset": "ETH", "day_volume": 0.0, "ok": False, "floor": 1_000_000.0})
    market["floor"] = 0.0
    assert live_liquidity.volume_floor("ETH") == {"asset": "ETH", "day_volume": 0.0, "ok": True, "floor": 0.0}


def test_public_feed_outage_is_coalesced_and_recovers_without_stale_volume(
    forven_db: Path, market: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    started, finish = threading.Event(), threading.Event()
    calls = []

    def offline(asset: str) -> None:
        calls.append(asset)
        started.set()
        assert finish.wait(3)
        raise TimeoutError("synthetic public outage")

    monkeypatch.setattr(live_liquidity, "_fetch_ctx", offline)
    with ThreadPoolExecutor(max_workers=6) as pool:
        first = pool.submit(live_liquidity.volume_floor, "ETH")
        try:
            assert started.wait(1)
            pending = [pool.submit(live_liquidity.volume_floor, asset) for asset in ("BTC", "ETH", "SOL", "XLM")]
            assert all(row.result(timeout=1) is None for row in pending)
        finally:
            finish.set()
        assert first.result(timeout=1) is None
    assert calls == ["ETH"]
    assert all(live_liquidity.volume_floor(f"COIN{i}") is None for i in range(100))
    assert calls == ["ETH"]
    restored = Mock(return_value={"dayNtlVlm": "5000000"})
    monkeypatch.setattr(live_liquidity, "_fetch_ctx", restored)
    market["now"] += live_liquidity.VOLUME_RETRY_SECONDS
    assert live_liquidity.volume_floor("ETH")["ok"]
    restored.assert_called_once_with("ETH")
    market["floor"] = 6_000_000
    assert live_liquidity.volume_floor("ETH")["ok"] is False


def test_a_missing_coin_in_a_good_public_snapshot_does_not_hold_other_markets(
    forven_db: Path, market: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    post = Mock(return_value=[{"universe": [{"name": "BTC"}]}, [{"dayNtlVlm": "12000000"}]])
    monkeypatch.setattr(liquidity, "_post_info", post)
    monkeypatch.setattr(live_liquidity, "_fetch_ctx", liquidity.fetch_asset_ctx)
    assert live_liquidity.volume_floor("MISSING") is None
    assert live_liquidity.volume_floor("BTC")["ok"]
    post.assert_called_once_with({"type": "metaAndAssetCtxs"})


def test_testnet_opt_out_only_skips_volume_and_still_checks_live_risk(
    forven_db: Path, market: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _live_capture(monkeypatch, equity=1000)
    monkeypatch.setattr(scanner, "_kernel_entry_geometry", lambda *a: ({"entry_price": 100.0, "size_fraction": .1}, 100.0, False))
    monkeypatch.setattr(liquidity, "_load_settings", lambda: {"live_liquidity_guard_enabled": False})
    monkeypatch.setattr("forven.exchange.risk.orders_resolve_to_mainnet", lambda: False)
    fetch = Mock(return_value=None)
    risk = Mock(return_value=(False, 0.0, "refused"))
    monkeypatch.setattr(live_liquidity, "_fetch_ctx", fetch)
    monkeypatch.setattr("forven.exchange.risk.can_open", risk)
    assert "refused" in _signal()
    fetch.assert_not_called()
    risk.assert_called_once()
    assert not calls
    monkeypatch.setattr("forven.exchange.risk.orders_resolve_to_mainnet", lambda: True)
    assert "volume unavailable" in _signal()
    fetch.assert_called_once_with("ETH")
    risk.assert_called_once()
    assert not calls
