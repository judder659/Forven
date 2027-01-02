"""Repeatable, profile-free portfolio benchmark on a temporary SQLite database.

    python -m forven.portfolio.benchmark

Times start with a sealed batch and exclude signal generation, external quotes
and exchange access. Each persisted receipt is checked after closing the writer.
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from math import ceil
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter_ns

from forven.portfolio import examples, ledger, schema
from forven.portfolio.models import Batch, identity


def _cohort(index: int, crowded: bool) -> Batch:
    signals = tuple(
        examples.intent(
            "A23" if crowded else ("A17", "A23", "B04")[i % 3],
            strategy_id=f"F{i:03}",
        )
        for i in range(68)
    )
    return examples.batch(
        *signals,
        run_id="contention" if crowded else "mixed",
        snapshot=examples.account(
            free_slots=25, as_of_ms=examples.T + index, generation=index + 1
        ),
    )


def _summary(samples: list[int]) -> dict[str, float]:
    ordered = sorted(samples)
    return {
        "median": round(median(ordered) / 1e6, 3),
        "p95": round(ordered[ceil(0.95 * len(ordered)) - 1] / 1e6, 3),
        "max": round(ordered[-1] / 1e6, 3),
    }


def _measure(path: Path, iterations: int, *, crowded: bool) -> dict:
    timings: dict[str, list[int]] = defaultdict(list)
    expected: dict[str, str] = {}
    outcomes: Counter[str] = Counter()
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        if conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
            raise RuntimeError("wal_unavailable")
        conn.execute("PRAGMA synchronous=FULL")
        schema.install(conn)
        for n in range(iterations):
            batch = _cohort(n, crowded)
            start = perf_counter_ns()
            data = ledger.evaluations(batch)
            prepared = ledger.prepare_batch(**data)
            scope = identity(data["scope"], batch.mode, batch.run_id)
            ready = perf_counter_ns()
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                ledger.policy(conn, scope, batch.policy)
                ledger.write_batch(conn, prepared)
            end = perf_counter_ns()
            timings["evaluate_and_prepare"].append(ready - start)
            timings["write_and_commit"].append(end - ready)
            timings["sealed_to_commit"].append(end - start)
            if not data["complete"] or len(prepared.rows) != 68:
                raise ValueError("incomplete_benchmark")
            outcomes.update(data["summary"]["counts"])
            expected[prepared.batch_id] = identity(data["decisions"])
        if (
            len(expected) != iterations
            or conn.execute("PRAGMA foreign_key_check").fetchone()
        ):
            raise ValueError("invalid_benchmark_ledger")
    with closing(sqlite3.connect(path)) as conn:
        for key, digest in expected.items():
            start = perf_counter_ns()
            restored = ledger.load(conn, key)
            rows = conn.execute(
                """
                SELECT payload FROM portfolio_decisions
                WHERE batch_id=? ORDER BY rowid
            """,
                (key,),
            ).fetchall()
            receipts = [json.loads(row[0]) for row in rows]
            timings["load_and_decode"].append(perf_counter_ns() - start)
            recalculated = ledger.evaluations(restored)["decisions"]
            if identity(receipts) != digest or receipts != recalculated:
                raise ValueError("receipt_mismatch")
    return {
        "batches": iterations,
        "signals_per_batch": 68,
        "verified_decisions": sum(outcomes.values()),
        "outcomes": dict(outcomes),
        "closed_db_bytes": path.stat().st_size,
        "ms": {key: _summary(values) for key, values in timings.items()},
    }


def benchmark(iterations: int = 32) -> dict:
    if not 1 <= iterations <= 100:
        raise ValueError("invalid_iterations")
    with TemporaryDirectory(prefix="portfolio-benchmark-") as directory:
        return {
            name: _measure(
                Path(directory) / name, iterations, crowded=name == "contention"
            )
            for name in ("mixed", "contention")
        }


if __name__ == "__main__":
    print(json.dumps(benchmark(), indent=2, sort_keys=True))
