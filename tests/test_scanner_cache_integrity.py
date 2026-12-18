"""Paper replay caches must identify all inputs and release retired legs."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import pandas as pd
import pytest

from forven import scanner
from forven.strategies.execution_kernel import KernelResult
from tests.test_scanner_kernel_paper_integration import _frame
from tests.test_scanner_kernel_walk_cache import PARAMS, STRAT_ID, _setup


def _key(frame: pd.DataFrame) -> tuple | None:
    return scanner._kernel_walk_cache_key(STRAT_ID, {}, {}, PARAMS, "BTC", "1h", frame)


@pytest.mark.parametrize("correction", ["volume", "timestamp", "funding_rate", "venue"])
def test_identical_endpoint_does_not_mask_a_corrected_bar_or_source(
    monkeypatch: pytest.MonkeyPatch, correction: str,
) -> None:
    monkeypatch.setattr(scanner, "_scanner_settings", lambda: {})
    original = _frame(n=200).assign(funding_rate=0.00001)
    corrected = original.copy()
    if correction == "timestamp":
        stamps = list(corrected.index)
        stamps[4] += pd.Timedelta(seconds=15)
        corrected.index = pd.DatetimeIndex(stamps)
    elif correction == "venue":
        corrected.attrs["forven_candle_source"] = {"venue": "other"}
    else:
        corrected.loc[corrected.index[4], correction] *= 2
    assert _key(original) == _key(original.copy())
    assert _key(original) != _key(corrected)
    enriched = Mock(side_effect=lambda df, *_: df)
    monkeypatch.setattr(scanner, "_enrich_scan_frame", enriched)
    scanner._shared_enriched_scan_frame(original, "BTC", "1h")
    result = scanner._shared_enriched_scan_frame(corrected, "BTC", "1h")
    assert enriched.call_count == 2
    pd.testing.assert_frame_equal(result, corrected)


def test_corrected_closed_bar_replays_the_paper_strategy(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, strategy, state = _setup(monkeypatch)
    data = _frame().iloc[:state["i"]].copy()
    monkeypatch.setattr(scanner, "fetch_candles", lambda *args, **kwargs: data.copy())
    seen = []

    def enriched(frame: pd.DataFrame, *_: object) -> pd.DataFrame:
        seen.append(float(frame["volume"].iloc[-12]))
        return frame

    monkeypatch.setattr(scanner, "_enrich_scan_frame", enriched)
    for volume in (1000.0, 1000.0, 4500.0, 4500.0):
        data.loc[data.index[-12], "volume"] = volume
        scanner.manage_positions_via_kernel(STRAT_ID, strategy, account_equity=10000)
    assert state["walks"] == 2
    assert seen == [1000.0, 4500.0]


@pytest.mark.parametrize("setting", ["per_bar_kernel_adapter", "market_data_source", "default_leverage"])
def test_operator_changes_invalidate_the_cached_replay(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, setting: str,
) -> None:
    _, strategy, state = _setup(monkeypatch)
    strategy["params"].pop("leverage")
    settings = {"default_leverage": 1.0, "per_bar_kernel_adapter": True, "market_data_source": "binance"}
    monkeypatch.setattr(scanner, "_scanner_settings", lambda: settings)
    monkeypatch.setattr("forven.api_core.get_settings", lambda: settings)
    scanner.manage_positions_via_kernel(STRAT_ID, strategy, account_equity=10000)
    settings[setting] = {
        "default_leverage": 3.0, "per_bar_kernel_adapter": False, "market_data_source": "hyperliquid",
    }[setting]
    scanner.manage_positions_via_kernel(STRAT_ID, strategy, account_equity=10000)
    assert state["walks"] == 2


def test_expired_legs_are_released_and_total_storage_stays_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scanner, "_KERNEL_WALK_CACHE_MAX_ENTRIES", 3, raising=False)
    monkeypatch.setattr(scanner, "_ENRICHED_FRAME_MAX_ENTRIES", 3, raising=False)
    monkeypatch.setattr(scanner, "_enrich_scan_frame", lambda frame, *_: frame)
    monkeypatch.setattr(scanner, "_scanner_settings", lambda: {})
    frame = _frame(n=40)
    result = KernelResult()
    for i in range(8):
        key = (str(i), "BTC", "1h", ("x",), "{}")
        scanner._kernel_walk_cache_put(key, frame, result)
        scanner._shared_enriched_scan_frame(frame, str(i), "1h")
    assert len(scanner._KERNEL_WALK_CACHE) == len(scanner._ENRICHED_FRAME_CACHE) == 3
    assert len(scanner._ENRICHED_FRAME_LOCKS) <= 3
    assert scanner._kernel_walk_cache_get(key) is not None
    monkeypatch.setattr(scanner, "_kernel_walk_cache_ttl", lambda _: -1.0)
    assert scanner._kernel_walk_cache_get(key) is None
    assert len(scanner._KERNEL_WALK_CACHE) == 2


def test_one_enrichment_per_market_under_contention(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scanner, "_scanner_settings", lambda: {})
    enriched = Mock(side_effect=lambda frame, *_: frame.assign(funding_rate=0.0005))
    monkeypatch.setattr(scanner, "_enrich_scan_frame", enriched)
    data = _frame(n=75)
    with ThreadPoolExecutor(max_workers=6) as pool:
        frames = list(pool.map(lambda _: scanner._shared_enriched_scan_frame(data.copy(), "BTC", "1h"), range(12)))
    assert enriched.call_count == 1
    frames[0].iloc[1, 1] = 0.0
    assert frames[1].iloc[1, 1] == data.iloc[1, 1]


def test_cache_preserves_nested_trade_and_exit_metadata() -> None:
    result = KernelResult(
        closed_trades=[{"pnl_pct": 0.05}, {"details": {"prices": [42.0]}}],
        exit_signals={"long": ["1"]},
    )
    key = ("nested", "BTC", "1h", ("x",), "{}")
    scanner._kernel_walk_cache_put(key, _frame(n=20), result)
    _, first = scanner._kernel_walk_cache_get(key)
    first.closed_trades[0]["pnl_pct"] = -5.0
    first.closed_trades[1]["details"]["prices"].clear()
    first.exit_signals["long"].append("2")
    _, second = scanner._kernel_walk_cache_get(key)
    assert second.closed_trades == result.closed_trades
    assert second.exit_signals == result.exit_signals


@pytest.mark.parametrize("execution_type", ["paper", "live"])
def test_invalid_execution_inputs_skip_with_a_revalidation_action(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, execution_type: str,
) -> None:
    _, strategy, state = _setup(monkeypatch)
    strategy["execution_contract"] = {"leverage": "bad-leverage"}
    diagnostics = {}
    out = scanner.manage_positions_via_kernel(
        STRAT_ID, strategy, execution_type=execution_type, account_equity=10000, diagnostics=diagnostics,
    )
    assert out is scanner.KERNEL_SKIP_SCAN
    assert state["walks"] == 0
    assert "confirmation" in diagnostics[STRAT_ID]["reason"].lower()
    assert "contract" in diagnostics[STRAT_ID]["reason"].lower()


def test_multi_coin_sweep_reuses_unchanged_paper_walks() -> None:
    # One pass must fit even when several markets share a strategy ID.
    frame = _frame(n=4)
    result = KernelResult()
    keys = [(str(sid), asset, "4h", ("closed",), "{}")
            for sid in range(600) for asset in ("BTC", "ETH", "SOL")]
    for key in keys:
        scanner._kernel_walk_cache_put(key, frame, result)
    hits = 0
    for key in keys:
        if scanner._kernel_walk_cache_get(key) is None:
            scanner._kernel_walk_cache_put(key, frame, result)
        else:
            hits += 1
    assert hits == len(keys)
