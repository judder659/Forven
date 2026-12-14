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
            assert json.loads(record["metrics_json"]) == {"rsi": 61}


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

    def evidence(conn, strategy_id):
        assert not conn.in_transaction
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
