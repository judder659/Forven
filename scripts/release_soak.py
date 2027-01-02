"""Exercise simulation, history and SQLite recovery on disposable synthetic data.

Run from a clean source checkout with test dependencies. No server is started.
Example: python scripts/release_soak.py --seconds 86400 --interval 30
"""

import argparse
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def check(value, message):
    if not value:
        raise RuntimeError(message)


def seed(db):
    with db.get_db() as conn:
        conn.execute("""INSERT INTO strategies
            (id, name, type, symbol, timeframe, params, status, created_at, updated_at)
            VALUES ('S00147','Sample','rsi_momentum','SOL/USDT','1h','{}','gauntlet','2026-01-01','2026-01-01')""")
        conn.executemany("""INSERT INTO backtest_results
            (result_id,strategy_id,result_type,symbol,timeframe,start_date,end_date,metrics_json,config_json,created_at)
            VALUES (?,'S00147','backtest','SOL/USDT','1h','2024-01-01','2025-01-01',?,'{}',?)""",
            ((f"BT-{i:05d}", json.dumps({"total_return_pct": i, "win_rate": 0.4}),
              "2025-01-01" if not i else "2026-01-01") for i in range(5001)))


def restore_check(db, home, checkpoint):
    snapshot = db.backup_db(home / "snapshot.db")
    with tempfile.TemporaryDirectory(dir=home) as target:
        with closing(sqlite3.connect(snapshot)) as src, closing(sqlite3.connect(Path(target) / "restored.db")) as dst:
            src.backup(dst)
            check(dst.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "restore integrity failed")
            saved = dst.execute("SELECT value FROM kv WHERE key='simulation_checkpoint'").fetchone()
            check(saved and json.loads(saved[0]) == checkpoint, "wrong checkpoint after restore")
            rows = dst.execute("""SELECT result_id, metrics_json FROM backtest_results
                JOIN strategies ON strategies.id = strategy_id WHERE strategies.name='Sample'
                ORDER BY result_id""").fetchall()
            check(len(rows) == 5001, "missing history after restore")
            for i, (key, metrics) in enumerate(rows):
                check(key == f"BT-{i:05d}" and json.loads(metrics) == {"total_return_pct": i, "win_rate": 0.4},
                      "history changed after restore")


def run(home, seconds, interval):
    import psutil

    from forven import db
    check(db.FORVEN_DB.resolve() == home / "forven.db", "unexpected data directory")
    db.init_db()
    seed(db)
    from forven import api_core as core
    from forven.routers.strategies import backtest_history
    from scripts.verify_release_soak import EXPECTED_DIGEST
    from tests import test_per_bar_kernel_adapter as fixture

    core._is_remote_configured = lambda: False
    core._fetch_remote_backtest_summaries = lambda **kwargs: []
    process = psutil.Process()
    started = next_backup = time.monotonic()
    cycle = 0
    while True:
        cycle += 1
        frame = fixture._soak_frame()
        reference = fixture._closed(fixture._run(fixture._VecSMA("VEC", {}), frame), frame)
        check(reference and reference == fixture._closed(fixture._run(fixture._PerBarSMA("PB", {}), frame), frame),
              "execution parity failure")
        digest = hashlib.sha256(json.dumps(reference, sort_keys=True, default=str, allow_nan=False).encode()).hexdigest()
        # Reject a stale reference on the first cycle instead of after a full day.
        check(len(reference) == 23 and digest == EXPECTED_DIGEST, "simulation differs from the release reference")
        checkpoint = {"cycle": cycle, "digest": digest}
        db.kv_set("simulation_checkpoint", checkpoint)
        before = time.monotonic()
        page = backtest_history(search="bt-00000")
        elapsed_ms = round((time.monotonic() - before) * 1000, 2)
        check(page["total"] == 1 and page["items"][0]["id"] == "BT-00000", "incorrect search")
        now = time.monotonic()
        finished = now - started >= seconds
        restored = now >= next_backup or finished
        if restored:
            restore_check(db, home, checkpoint)
            next_backup = now + 600
        print(json.dumps({**checkpoint, "elapsed_s": round(now - started, 2), "wall_time": time.time(),
                          "trades": len(reference),
                          "rss_bytes": process.memory_info().rss, "filter_ms": elapsed_ms,
                          "restored": restored, "finished": finished}), flush=True)
        if finished:
            break
        time.sleep(min(interval, seconds - (now - started)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=int, default=0)
    parser.add_argument("--interval", type=int, default=30)
    args = parser.parse_args()
    if args.seconds < 0 or args.interval < 1:
        parser.error("duration must be nonnegative and interval at least one second")
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    dirty = bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT))
    print(json.dumps({"revision": revision, "dirty": dirty, "start": time.time(), **vars(args)}), flush=True)
    with tempfile.TemporaryDirectory(prefix="forven-soak-") as temp:
        home = Path(temp).resolve()
        os.environ.update(HOME=temp, USERPROFILE=temp, FORVEN_HOME=temp, FORVEN_ALLOW_MAINNET="0",
                          FORVEN_DATA_DIR=str(home / "data/ohlcv"), FORVEN_REPO_RESULTS_DIR=str(home / "results"))
        sys.path.insert(0, str(ROOT))
        run(home, args.seconds, args.interval)


if __name__ == "__main__":
    main()
