"""Scanner telemetry and evidence reads should scale without per-row connections."""

import json
import sqlite3
from contextlib import contextmanager

from forven import db, scanner
from forven.strategies import execution_contract


def _matrix(monkeypatch, count: int) -> list[dict]:
    rows = [
        {"strategy_id": f"S{i}", "strategy": {"asset": "BTC"},
         "signal": {"price": 10, "adx": 5, "rsi": 61, "entry_signal": i % 3 == 0,
                    "exit_signal": i % 3 == 1, "block_reason": "none_due"}}
        for i in range(count)
    ]
    monkeypatch.setattr(scanner, "_scan_asset_group", lambda *args: rows)
    signals, evaluated = scanner._evaluate_signal_matrix(
        {row["strategy_id"]: row["strategy"] for row in rows}, {}, {}, {},
    )
    assert evaluated == rows
    assert len(signals) == count
    return evaluated


def test_bounded_batches_preserve_result_ids_and_skip_only_invalid_rows(forven_db, monkeypatch) -> None:
    with db.get_db() as conn:
        conn.execute("""CREATE TRIGGER reject_row BEFORE INSERT ON scanner_signal_results
                        WHEN NEW.strategy_id='S3' BEGIN SELECT RAISE(ABORT, 'bad signal'); END""")
    opens = []
    original = db.get_db_best_effort

    def track(*args, **kwargs):
        opens.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(db, "get_db_best_effort", track)
    rows = _matrix(monkeypatch, 130)
    assert len(opens) == 3
    with db.get_db() as conn:
        saved = {r["strategy_id"]: dict(r) for r in conn.execute("SELECT * FROM scanner_signal_results")}
    assert len(saved) == 129
    assert rows[3]["signal_result_ids"] == {"entry": None}
    for i, item in enumerate(rows):
        if i == 3:
            continue
        record = saved[item["strategy_id"]]
        kind = ("entry", "exit", "evaluate")[i % 3]
        assert record["signal_type"] == kind
        assert record["executed"] == 0
        if kind == "evaluate":
            assert "signal_result_ids" not in item
            assert record["matched"] == 0 and record["block_reason"] == "none_due"
        else:
            assert item["signal_result_ids"] == {kind: record["id"]}
            assert record["matched"] == 1 and record["block_reason"] == "evaluation_only"
            assert json.loads(record["metrics_json"])["rsi"] == 61
        assert json.loads(record["metrics_json"])["environment"] == "unknown"


def test_rolled_back_batch_does_not_publish_result_ids(forven_db, monkeypatch) -> None:
    original = db.get_db_best_effort

    @contextmanager
    def fail_commit(*args, **kwargs):
        with original(*args, **kwargs) as conn:
            yield conn
            raise sqlite3.OperationalError("commit failed")

    monkeypatch.setattr(db, "get_db_best_effort", fail_commit)
    rows = _matrix(monkeypatch, 5)
    assert rows[0]["signal_result_ids"] == {"entry": None}
    assert rows[1]["signal_result_ids"] == {"exit": None}
    with db.get_db() as conn:
        assert not conn.execute("SELECT * FROM scanner_signal_results").fetchall()


def test_load_reuses_read_connection_and_rechecks_each_strategy(forven_db, monkeypatch) -> None:
    with db.get_db() as conn:
        conn.executemany(
            """INSERT INTO strategies(id,name,type,symbol,timeframe,params,status,stage,created_at,updated_at)
               VALUES (?,?,'rsi_momentum','BTC','1h','{}','paper','paper',datetime('now'),datetime('now'))""",
            [(sid, sid) for sid in ("S00001", "S00002", "S00003")],
        )
    checks = {}

    def evidence(conn: sqlite3.Connection, strategy_id: str, *, include_paper_recheck: bool) -> dict:
        assert not conn.in_transaction
        assert include_paper_recheck is True
        checks[strategy_id] = conn
        if strategy_id == "S00002":
            raise sqlite3.OperationalError("evidence unavailable")
        return {}

    monkeypatch.setattr(execution_contract, "accepted_execution", evidence)
    loaded = scanner._load_deployed_strategies()
    assert set(checks) == {"S00001", "S00002", "S00003"}
    assert len(set(checks.values())) == 1
    assert "temporarily unavailable" in loaded["S00002"]["execution_identity_error"]
    assert "unverified" in loaded["S00003"]["execution_identity_error"]


def test_contention_drops_only_telemetry_and_resumes_on_next_pass(forven_db, monkeypatch) -> None:
    waits = []
    original = db.get_db_best_effort

    def track(timeout_seconds=0.25):
        waits.append(timeout_seconds)
        return original(timeout_seconds)

    monkeypatch.setattr(db, "get_db_best_effort", track)
    with db.get_db_immediate():
        rows = _matrix(monkeypatch, 130)
        assert rows[0]["signal_result_ids"] == {"entry": None}
        assert rows[-1]["signal_result_ids"] == {"entry": None}
    assert len(waits) == 3 and sum(waits) <= 0.25
    assert _matrix(monkeypatch, 1)[0]["signal_result_ids"]["entry"] is not None


def test_malformed_signal_fields_do_not_discard_neighbouring_rows(forven_db) -> None:
    row = {"strategy_id": "S1", "symbol": "BTC", "signal_type": "entry", "matched": True}
    ids = db.record_signal_results([row, {**row, "price": "bad"}, {**row, "symbol": "\ud800"}, row])
    assert ids[0] and ids[-1] and ids[0] != ids[-1]
    assert ids[1:3] == [None, None]


def test_signal_workers_share_only_the_connection_and_see_committed_updates(forven_db, monkeypatch) -> None:
    import time
    from types import SimpleNamespace

    import pandas as pd
    import pytest

    from forven import market_data
    from forven.market_cache import publish_candle_snapshot

    # Use real candle and enrichment lookups, with synthetic cached inputs only.
    end = pd.Timestamp.now(tz="UTC").floor("h") - pd.Timedelta(hours=1)
    times = pd.date_range(end=end, periods=300, freq="h")
    rows = [{"t": t.isoformat(), "open": 100, "high": 102, "low": 99, "close": 101, "volume": 80}
            for t in times]
    start_ms, end_ms = (int(t.timestamp() * 1000) for t in (times[0], times[-1]))
    db.kv_set("forven:settings", {"scanner_allow_direct_market_fetch": False, "market_data_source": "binance"})
    observed = {}

    class Probe:
        compatible_regimes = {"TREND_UP"}

        def __init__(self, asset: str) -> None:
            self.asset = asset

        def generate_signal(self, df: pd.DataFrame) -> dict:
            with db.kv_read_scope() as connection:
                previous = db.kv_get(self.asset, 0)
                observed.setdefault(self.asset, []).append((connection, previous, connection.in_transaction))
                db.kv_set(self.asset, previous + 1)
            return {"price": float(df.close.iloc[-1])}

    strategies = {}
    regimes = {}
    for asset in ("AAA", "BBB"):
        publish_candle_snapshot(asset, rows, "test")
        key = f"{asset}/USDT"
        window = (time.time(), start_ms, end_ms)
        monkeypatch.setitem(market_data._FUNDING_SERIES_CACHE, key, (*window, [], False))
        monkeypatch.setitem(market_data._OI_SERIES_CACHE, key, (*window, "1h", []))
        regimes[asset] = SimpleNamespace(regime="TREND_UP", confidence=1, adx=30)
        for i in range(3):
            strategies[f"{asset}-{i}"] = {"type": "ema_cross", "asset": asset}

    registry = {sid: Probe(strategy["asset"]) for sid, strategy in strategies.items()}
    signals, _ = scanner._evaluate_signal_matrix(strategies, registry, {}, regimes)
    assert len(signals) == 6
    assert all(signal["price"] == 101 for signal in signals.values())
    assert set(observed) == set(regimes)
    for reads in observed.values():
        conn = reads[0][0]
        assert reads == [(conn, i, False) for i in range(3)]
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            _ = conn.in_transaction
    assert observed["AAA"][0][0] is not observed["BBB"][0][0]


def test_unavailable_shared_connection_does_not_drop_an_asset_group(tmp_path, monkeypatch) -> None:
    # A directory cannot be opened as a SQLite database. A failed attempt
    # to share the reader must still produce the usual per-row diagnostics.
    monkeypatch.setattr(db, "FORVEN_DB", tmp_path)
    strategies = {sid: {"asset": "AAA", "type": "ema_cross"} for sid in ("A", "B")}
    signals, rows = scanner._evaluate_signal_matrix(strategies, {}, {}, {})
    assert [row["strategy_id"] for row in rows] == ["A", "B"]
    assert all("failed to fetch candles" in signals[sid]["block_reason"] for sid in strategies)
