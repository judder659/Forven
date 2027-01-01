"""Exercise the paths shared by concurrent API and runtime workers."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import threading
import time
from unittest.mock import Mock

import pytest

from forven import db, market_data, migrations


def test_worker_waits_through_the_archive_deadline(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from forven.storage_archive import MAX_UPGRADE_BACKUP_SECONDS

    locks = Mock(wraps=db.FileLock)
    monkeypatch.setattr(db, "FileLock", locks)
    db.init_runtime_db(worker=True)
    migration_lock = next(call for call in locks.call_args_list if str(call.args[0]).endswith(".migration.lock"))
    assert migration_lock.kwargs["timeout"] > MAX_UPGRADE_BACKUP_SECONDS


def test_warm_start_does_not_compete_with_an_active_writer(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    db.init_runtime_db(worker=True)
    monkeypatch.setattr(db, "_INITIALIZED_DATABASES", set())
    migrate = Mock(side_effect=AssertionError("replayed bulk migration"))
    monkeypatch.setattr(db, "_run_migrations", migrate)
    with db.get_db_immediate() as writer:
        writer.execute("INSERT INTO kv(key,value) VALUES ('heartbeat','1')")
        db.init_runtime_db(worker=True)
    assert db._database_identity() in db._INITIALIZED_DATABASES
    migrate.assert_not_called()


@pytest.mark.parametrize("invalidate", ["ddl", "migration", "legacy", "failed", "newer", "repair"])
def test_worker_rechecks_schema_before_reusing_a_success(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, invalidate: str,
) -> None:
    db.init_runtime_db(worker=True)
    migrate = Mock(wraps=db._run_migrations)
    monkeypatch.setattr(db, "_run_migrations", migrate)
    if invalidate == "migration":
        monkeypatch.setattr(migrations, "MIGRATIONS", [
            *migrations.MIGRATIONS, migrations.Migration("missing", lambda conn: None),
        ])
    elif invalidate == "legacy":
        with db.get_db() as conn:
            conn.execute("DELETE FROM schema_migrations WHERE name=?", (f"legacy_bulk_v{db.SCHEMA_VERSION}",))
    elif invalidate == "failed":
        db.kv_set(db.SCHEMA_MIGRATION_FAILED_KV_KEY, {"failures": ["previous failure"]})
    elif invalidate == "repair":
        migrate.side_effect = sqlite3.OperationalError("interrupted")
        with pytest.raises(sqlite3.OperationalError, match="interrupted"):
            db.init_runtime_db()
        migrate.side_effect = None
        migrate.reset_mock()
    elif invalidate == "newer":
        with db.get_db() as conn:
            conn.execute("INSERT INTO schema_version VALUES (?)", (db.SCHEMA_VERSION + 1,))
        with pytest.raises(RuntimeError, match="newer"):
            db.init_runtime_db(worker=True)
        assert db._database_identity() not in db._INITIALIZED_DATABASES
        return
    else:
        with db.get_db() as conn:
            conn.execute("DROP INDEX idx_backtest_results_result_type")
    db.init_runtime_db(worker=True)
    migrate.assert_called_once()
    assert db._database_identity() in db._INITIALIZED_DATABASES
    assert db.kv_get(db.SCHEMA_MIGRATION_FAILED_KV_KEY) is None


def test_concurrent_prices_and_candles_share_one_market_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    start = threading.Barrier(6)
    def markets() -> dict:
        time.sleep(0.05)
        return {"BTC/USDT:USDT": {"swap": True, "linear": True}}
    client = Mock()
    client.load_markets.side_effect = markets
    monkeypatch.setattr(market_data, "_PERP_MARKETS_CACHE", {"symbols": frozenset(), "loaded_at": 0.0})
    monkeypatch.setattr(market_data, "_BINANCE_COOLDOWN_UNTIL", 0.0)
    monkeypatch.setattr(market_data, "_binance_futures_exchange", lambda: client)

    def discover(_: int) -> str:
        start.wait(timeout=5)
        return market_data.resolve_binance_market("BTC")[2]
    with ThreadPoolExecutor(max_workers=6) as pool:
        assert list(pool.map(discover, range(6))) == ["perp"] * 6
    client.load_markets.assert_called_once()


def test_failed_discovery_does_not_stampede_or_change_a_known_market(monkeypatch: pytest.MonkeyPatch) -> None:
    client = Mock()
    client.load_markets.side_effect = TimeoutError()
    monkeypatch.setattr(market_data, "_BINANCE_COOLDOWN_UNTIL", 0.0)
    monkeypatch.setattr(market_data, "_PERP_MARKETS_CACHE", {
        "symbols": frozenset({"BTC/USDT:USDT"}), "loaded_at": 0.0,
    })
    monkeypatch.setattr(market_data, "_binance_futures_exchange", lambda: client)
    for _ in range(12):
        assert market_data.resolve_binance_market("BTC")[2] == "perp"
    client.load_markets.assert_called_once()
    assert market_data._PERP_MARKETS_CACHE["loaded_at"] == 0.0


def test_missing_listings_do_not_make_a_perpetual_a_spot_pair(monkeypatch: pytest.MonkeyPatch) -> None:
    client = Mock()
    client.load_markets.side_effect = TimeoutError()
    monkeypatch.setattr(market_data, "_BINANCE_COOLDOWN_UNTIL", 0.0)
    monkeypatch.setattr(market_data, "_PERP_MARKETS_CACHE", {"symbols": frozenset(), "loaded_at": 0.0})
    monkeypatch.setattr(market_data, "_binance_futures_exchange", lambda: client)
    spot = Mock()
    monkeypatch.setattr(market_data, "_binance_exchange", spot)
    for _ in range(2):
        with pytest.raises(RuntimeError, match="market discovery"):
            market_data.resolve_binance_market("BTC")
    client.load_markets.assert_called_once()
    spot.assert_not_called()


@pytest.mark.asyncio
async def test_daily_learning_uses_verified_reader_during_active_writes(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.jobs import daily_learning

    db.init_runtime_db(worker=True)

    def read_receipt() -> str:
        with db.get_db() as conn:
            return conn.execute("SELECT value FROM kv WHERE key=?", (db._WORKER_SCHEMA_KEY,)).fetchone()[0]

    receipt = read_receipt()
    main_thread = threading.get_ident()
    migrate = Mock(side_effect=AssertionError("daily learning attempted a schema repair"))
    monkeypatch.setattr(db, "_run_migrations", migrate)

    def verify_worker(*, worker: bool) -> None:
        assert worker and threading.get_ident() != main_thread
        db.init_runtime_db(worker=worker)

    monkeypatch.setattr(daily_learning, "init_runtime_db", verify_worker)
    with db.get_db_immediate() as writer:
        writer.execute("INSERT INTO kv(key, value) VALUES ('concurrent_scan','1')")
        await daily_learning.run_daily_learning()
    assert receipt and read_receipt() == receipt
    migrate.assert_not_called()
