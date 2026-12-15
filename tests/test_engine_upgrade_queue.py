"""An engine upgrade must drain the backlog once, even with concurrent schedulers."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from time import perf_counter

import pytest

from forven.db import get_db
from forven.engine_provenance import BACKTEST_ENGINE_VERSION
from forven.gauntlet.engine import requeue_stale_engine_artifacts
from forven.gauntlet.settings import build_settings_snapshot
from forven.gauntlet.store import create_or_get_workflow
from tests.test_engine_provenance import _insert_result, _strategy


@pytest.mark.parametrize("workers", [1, 2])
def test_upgrade_backlog_drains_once(forven_db, workers: int) -> None:
    settings = build_settings_snapshot()
    groups = ["old"] * 120 + ["cancelled"] * 20 + ["current"] * 20 + ["unknown"] * 10 + ["running"] * 10
    expected: dict[str, str] = {}
    for i, group in enumerate(groups):
        sid = _strategy(name=f"Upgrade fixture {i}")
        wid = create_or_get_workflow(strategy_id=sid, created_by="pytest", settings_snapshot=settings)["id"]
        version = {"current": BACKTEST_ENGINE_VERSION, "unknown": None}.get(group, BACKTEST_ENGINE_VERSION - 1)
        _insert_result(sid, "walk_forward", result_id=f"result-{i}", engine_version=version)
        status = group if group in {"cancelled", "running"} else "passed"
        expected[wid] = "pending" if group == "old" else status
        with get_db() as conn:
            conn.execute("UPDATE gauntlet_workflows SET status=? WHERE id=?", (status, wid))
            if group == "running":
                assert conn.execute("UPDATE gauntlet_steps SET status='running' WHERE workflow_id=?", (wid,)).rowcount

    start = Barrier(workers, timeout=30)

    def sweep() -> tuple[int, float]:
        start.wait()
        before = perf_counter()
        summary = requeue_stale_engine_artifacts(limit=20)
        return summary["reset"], round((perf_counter() - before) * 1000, 1)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        samples = []
        for _ in range(6 // workers + 2):
            futures = [pool.submit(sweep) for _ in range(workers)]
            samples.extend(future.result(timeout=90) for future in futures)
    print("Resets and elapsed milliseconds per sweep", samples)
    assert [count for count, _ in samples] == [20] * 6 + [0] * (2 * workers)
    with get_db() as conn:
        assert dict(conn.execute("SELECT id, status FROM gauntlet_workflows")) == expected
        events = conn.execute("""SELECT workflow_id, COUNT(*) FROM gauntlet_events
                                 WHERE event_type='workflow_reset' GROUP BY workflow_id""")
        assert dict(events) == {wid: 1 for wid, status in expected.items() if status == "pending"}
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
