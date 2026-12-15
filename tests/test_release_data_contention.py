"""Concurrent first downloads and catalog reads on disposable data."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import os
import threading
from unittest.mock import Mock

import duckdb
from filelock import FileLock
import pytest

from forven import data, market_data, preflight
from forven.dataeng.catalog import Catalog


@pytest.mark.parametrize("venue", [False, True])
def test_first_download_resolves_one_root_before_the_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, venue: bool,
) -> None:
    # Simulate an alias which only resolves canonically at the existing
    # parent. Windows normalizes existing components of new paths.
    alias = tmp_path / "SHORT~1"
    real = tmp_path / "Data with spaces"
    monkeypatch.setattr(data, "DATA_DIR", alias)
    original = Path.resolve

    def resolve(path: Path, strict: bool = False) -> Path:
        if path == alias:
            return real
        return original(path, strict=strict)

    monkeypatch.setattr(Path, "resolve", resolve)
    actual = data.venue_parquet_path("okx", "spot", "BTC/USDT", "1h") if venue else data.parquet_path("BTC/USDT", "1h")
    assert actual.is_relative_to(real)
    assert actual.name == "1h.parquet"
    assert not real.exists()


def test_parallel_canonical_and_venue_paths_reject_redirected_series(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "Data with spaces" / "ohlcv"
    monkeypatch.setattr(data, "DATA_DIR", root)
    start = threading.Barrier(4)

    def create(index: int) -> Path:
        start.wait(timeout=10)
        result = (data.venue_parquet_path("okx", "spot", "BTC-USDT", "1h")
                  if index % 2 else data.parquet_path("BTC/USDT", "1h"))
        result.parent.mkdir(parents=True, exist_ok=True)
        return result

    with ThreadPoolExecutor(max_workers=4) as pool:
        paths = set(pool.map(create, range(4)))
    assert len(paths) == 2 and all(p.is_relative_to(root.resolve()) for p in paths)
    outside = tmp_path / "other"
    outside.mkdir()
    for parent in (root, root / "source=okx" / "market=spot"):
        redirect = parent / "ETH-USDT"
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(outside), str(redirect))
        else:
            redirect.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="escapes"):
        data.parquet_path("ETH-USDT", "1h")
    with pytest.raises(ValueError, match="escapes"):
        data.venue_parquet_path("okx", "spot", "ETH-USDT", "1h")
    assert not list(outside.iterdir())


def test_catalog_waits_for_peer_and_rolls_back_a_failed_batch(tmp_path: Path) -> None:
    path = tmp_path / "catalog.duckdb"
    catalog = Catalog(path)
    lock = FileLock(path.with_name(".catalog.duckdb.lock"))
    with ThreadPoolExecutor(max_workers=1) as pool:
        with lock:
            started = threading.Event()

            def read() -> list[dict]:
                started.set()
                return catalog.list_symbol_registry()

            result = pool.submit(read)
            assert started.wait(5)
            with pytest.raises(TimeoutError):
                result.result(timeout=0.2)
        assert result.result(timeout=10) == []
    with pytest.raises(duckdb.Error):
        catalog.update_symbol_registry([
            *((f"A{i}-USDT", "perp", "active", None, None, i, "crypto") for i in range(256)),
            ("ETH-USDT", "perp", "active", "not a timestamp", None, None, "crypto"),
        ])
    assert catalog.list_symbol_registry() == []
    catalog.update_symbol_registry([
        ("ETH-USDT", "perp", "active", None, None, 15, "crypto"),
        ("BTC-USDT", "perp", "active", None, None, 30, "crypto"),
        ("ETH-USDT", "perp", "active", None, None, 31, "crypto"),
    ])
    assert [(r["symbol"], r["quote_volume_24h"]) for r in catalog.list_symbol_registry()] == [
        ("BTC-USDT", 30), ("ETH-USDT", 31),
    ]


def test_binance_clients_only_fetch_their_own_market_type(monkeypatch: pytest.MonkeyPatch) -> None:
    ccxt = Mock()
    monkeypatch.setattr(preflight, "load_ccxt", lambda: ccxt)
    monkeypatch.setattr(market_data, "_FUTURES_BINANCE_EXCHANGE", None)
    monkeypatch.setattr(market_data, "_BINANCE_EXCHANGE", None)
    market_data._binance_futures_exchange()
    market_data._binance_exchange()
    options = [c.args[0]["options"] for c in ccxt.binance.call_args_list]
    assert [o["fetchMarkets"]["types"] for o in options] == [["linear"], ["spot"]]
    assert options[0]["defaultType"] == "future"
