"""Compare observation pages with and without scan summaries on temporary SQLite data.

Run with Python from an isolated source checkout. The default exercises seven
days of 68 decisions every four minutes. No daemon, scanner or venue is used.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
from statistics import median
from time import perf_counter_ns

ROOT = Path(__file__).resolve().parents[1]
END_MS = 1_800_000_000_000
STEP_MS = 240_000
SLOTS = 68


def seed(scans: int) -> None:
    from forven import db
    from forven.portfolio import ledger, read_model
    from forven.portfolio.models import identity

    db.init_db()
    scope = read_model.snapshot()["scope_id"]
    for scan in range(scans):
        batch = identity("synthetic", scan)
        decisions = [
            {
                "decision_id": identity(batch, slot),
                "intent_id": identity(slot),
                "strategy_id": f"S{slot}",
                "asset": "DOGE",
                "side": "short",
                "stage": "probation",
                "family": "trend",
                "outcome": "skipped",
                "reasons": ["below_minimum"],
                "lot_check": "stage_short" if slot % 2 else "full_short",
                "fixture_padding": "x" * 700,
            }
            for slot in range(SLOTS)
        ]
        prepared = ledger.prepare_batch(
            batch_id=batch,
            snapshot_id=identity(scan),
            scope=scope,
            mode="observe",
            run_id="scanner",
            revision=None,
            as_of_ms=END_MS - scan * STEP_MS,
            complete=scan % 31 != 0,
            expected=SLOTS,
            received=SLOTS,
            inputs={},
            summary={},
            decisions=decisions,
        )
        with db.get_db_immediate() as conn:
            ledger.write_batch(conn, prepared)


def measure(scans: int, repeats: int) -> tuple[dict, dict]:
    from forven.portfolio import read_model

    times: dict[str, float] = {}
    pages: dict[str, dict] = {}

    def read(label: str, count: int, **filters: object) -> None:
        elapsed = []
        for _ in range(repeats):
            start = perf_counter_ns()
            page = read_model.decisions(as_of_ms=END_MS, limit=20, **filters)
            elapsed.append(perf_counter_ns() - start)
            if page["total"] != count or page != pages.setdefault(label, page):
                raise ValueError(f"Inconsistent history for {label}")
        times[label] = round(median(elapsed) / 1e6, 3)

    read("first_page", scans * SLOTS)
    read("second_page", scans * SLOTS, cursor=pages["first_page"]["next_cursor"])
    read("minimum_cause", scans * SLOTS // 2, lot_check="full_short")
    read("one_strategy", scans, strategy_id="S5")
    read("latest_day", min(scans, 360) * SLOTS, since_ms=END_MS - 86_400_000 + 1)
    return times, pages


def run(home: Path, scans: int, repeats: int) -> dict:
    from forven import db

    if db.FORVEN_DB.resolve() != home / "forven.db" or db.FORVEN_DB.exists():
        raise RuntimeError("Expected a new, isolated database")
    seed(scans)
    indexed, pages = measure(scans, repeats)
    size = db.FORVEN_DB.stat().st_size
    with db.get_db_immediate() as conn:
        # Only the disposable copy is changed. Leave the individual rows intact.
        conn.execute(
            "UPDATE portfolio_batches SET summary=json_remove(summary,'$.observation_groups')"
        )
    original, baseline = measure(scans, repeats)
    if pages != baseline:
        raise ValueError("Summary and detail queries disagree")
    return {
        "decisions": scans * SLOTS,
        "scans": scans,
        "database_bytes": size,
        "repeats": repeats,
        "pages_match": True,
        "median_ms": {"scan_summaries": indexed, "individual_receipts": original},
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scans", type=int, default=2520)
    parser.add_argument("--repeats", type=int, default=5)
    args = parser.parse_args()
    if not 1 <= args.scans <= 2520 or not 1 <= args.repeats <= 20:
        parser.error("Use 1–2520 scans and 1–20 repetitions")
    with tempfile.TemporaryDirectory(prefix="forven-history-") as directory:
        home = Path(directory).resolve()
        os.environ.update(
            HOME=directory,
            USERPROFILE=directory,
            FORVEN_HOME=directory,
            FORVEN_ALLOW_MAINNET="0",
            FORVEN_DATA_DIR=str(home / "data"),
            FORVEN_REPO_RESULTS_DIR=str(home / "results"),
        )
        sys.path.insert(0, str(ROOT))
        print(json.dumps(run(home, args.scans, args.repeats), indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
