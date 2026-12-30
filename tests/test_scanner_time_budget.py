"""An execution scan with a time budget ends on time and hands the rest on.

At a bar close every paper walk is cold. With 1,104 paper legs the pass took
310-470 s against a 270 s limit (2026-11): the scheduler reported it failed,
its thread kept the job lock, and later passes were skipped.
"""

import time

import pytest

from forven import scanner as sc


def _rows(ids):
    return [{"strategy_id": sid, "strategy": {"kind": "paper"}, "signal": {}} for sid in ids]


@pytest.fixture
def pool(monkeypatch):
    ran: list[str] = []
    monkeypatch.setattr(sc, "_get_account_equity", lambda: 1000.0)
    monkeypatch.setattr(sc, "_paper_kernel_execution_enabled", lambda: True)
    monkeypatch.setattr(sc, "_is_kernel_paper_strategy", lambda strat: strat.get("kind") == "paper")
    monkeypatch.setattr(sc, "_EXEC_POOL_WORKERS", 1)

    def item(row, equity, diagnostics, parts=None):
        ran.append(row["strategy_id"])
        return [f"did {row['strategy_id']}"]

    monkeypatch.setattr(sc, "_apply_execution_action_item", item)
    sc._DEFERRED_PAPER_IDS.clear()
    yield ran
    sc._DEFERRED_PAPER_IDS.clear()
    sc._SCAN_DEADLINE.set(None)


def test_without_a_budget_every_strategy_runs(pool):
    actions = sc._apply_execution_actions(_rows(["a", "b", "c"]), {}, {})
    assert pool == ["a", "b", "c"]
    assert len(actions) == 3


def test_spent_budget_defers_unstarted_paper_strategies(pool):
    sc._SCAN_DEADLINE.set(time.monotonic() - 1)
    timings: dict = {}
    actions = sc._apply_execution_actions(_rows(["a", "b", "c"]), {}, timings)
    assert pool == [] and actions == []
    assert timings["deferred"] == 3
    assert sc._DEFERRED_PAPER_IDS == {"a", "b", "c"}


def test_deferred_strategies_go_first_next_pass_and_are_then_cleared(pool):
    sc._DEFERRED_PAPER_IDS.update({"c"})
    sc._SCAN_DEADLINE.set(time.monotonic() + 60)
    sc._apply_execution_actions(_rows(["a", "b", "c"]), {}, {})
    assert pool == ["c", "a", "b"]
    assert sc._DEFERRED_PAPER_IDS == set()


def test_a_live_strategy_runs_even_when_the_budget_is_spent(pool):
    sc._SCAN_DEADLINE.set(time.monotonic() - 1)
    live = [{"strategy_id": "live1", "strategy": {"kind": "live"}, "signal": {}}]
    sc._apply_execution_actions(live + _rows(["p"]), {}, {})
    assert pool == ["live1"]
    assert sc._DEFERRED_PAPER_IDS == {"p"}


def test_the_scan_arms_the_deadline_only_for_strategies_without_a_position(monkeypatch):
    # The priority exit lane (open positions) runs before the deadline is armed,
    # so exits are always managed however little time is left.
    armed: list[tuple[list[str], bool]] = []
    phases: list[str] = []

    def fake_apply(rows, diagnostics=None):
        phases.append(sc._SCAN_EXEC_TIMINGS.get().get("phase"))
        armed.append(([r["strategy_id"] for r in rows], sc._SCAN_DEADLINE.get() is not None))
        return []

    def fake_matrix(strategies, *args, **kwargs):
        return {sid: {} for sid in strategies}, _rows(list(strategies))

    monkeypatch.setattr(sc, "_apply_execution_actions", fake_apply)
    monkeypatch.setattr(sc, "_evaluate_signal_matrix", fake_matrix)
    monkeypatch.setattr(sc, "_load_deployed_strategies", lambda: {"holding": {"asset": "BTC"}, "flat": {"asset": "BTC"}})
    monkeypatch.setattr(sc, "_open_position_strategy_ids", lambda: {"holding"})
    monkeypatch.setattr(sc, "_scanner_execution_enabled", lambda: True)
    monkeypatch.setattr(sc, "ensure_db_initialized", lambda: None)
    monkeypatch.setattr(sc, "sync_from_trades", lambda: None)
    monkeypatch.setattr(sc, "_load_live_price_cache", lambda: ({}, None))
    monkeypatch.setattr(sc, "_build_signal_diagnostics", lambda *a, **k: {})
    monkeypatch.setattr(sc, "_scan_trade_summary", lambda: (0, 0, 0.0))
    monkeypatch.setattr(sc, "kv_get", lambda key, default=None: default)
    monkeypatch.setattr(sc, "kv_set", lambda *a, **k: None)
    monkeypatch.setattr(sc, "log_activity", lambda *a, **k: None)
    monkeypatch.setattr(sc, "_paper_test_high_activity_enabled", lambda: False)

    sc._run_scan_impl(execute_positions=True, time_budget_seconds=200.0)
    assert phases == ["priority", "ordinary"]
    assert armed == [(["holding"], False), (["flat"], True)]
    assert sc._SCAN_DEADLINE.get() is None


@pytest.mark.parametrize("mode", [{}, {"live_only": False}, {"live_only": True}])
def test_run_scan_hands_the_budget_to_the_scan(monkeypatch: pytest.MonkeyPatch, mode: dict[str, bool]) -> None:
    seen: dict = {}
    monkeypatch.setattr(sc, "_scanner_execution_enabled", lambda: True)
    monkeypatch.setattr(sc, "_run_scan_impl", lambda **kwargs: seen.update(kwargs) or {})
    live_only = mode.get("live_only", False)
    sc.run_scan(execute_positions=True, time_budget_seconds=216.0, **mode)
    assert seen == {"execute_positions": True, "time_budget_seconds": 216.0, "live_only": live_only}
    seen.clear()
    sc.run_scan(execute_positions=True, **mode)
    assert seen == {"execute_positions": True, "live_only": live_only}


def test_scheduler_budget_leaves_room_inside_the_limit():
    from forven import scheduler

    job = {"schedule_type": "interval", "schedule_expr": "300000"}
    limit = scheduler._scanner_job_timeout_seconds(job, {})
    assert limit == 270.0
    assert 0 < limit * scheduler._SCANNER_TIME_BUDGET_FRACTION <= limit - 30


def test_execution_lane_timings_preserve_partial_admission_and_existing_totals(
    pool: list[str], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    from types import SimpleNamespace

    clock = [10.0]
    monkeypatch.setattr(sc, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    def apply(row: dict, equity: float, diagnostics: dict, parts: dict) -> list[str]:
        parts.update(kernel_candles=1.0, kernel_enrich=0.5, kernel_walk=3.0, kernel_sim=2.0)
        clock[0] += 5.0
        return [row["strategy_id"]]

    monkeypatch.setattr(sc, "_apply_execution_action_item", apply)
    sc._DEFERRED_PAPER_IDS.add("private-first")
    sc._SCAN_DEADLINE.set(12.0)
    timings: dict = {}
    with caplog.at_level("INFO", logger=sc.log.name):
        actions = sc._apply_execution_actions(_rows(["private-last", "private-first"]), {}, timings)
        sc._log_scan_timings("signal_execution", 5.0, {"execution": 5.0}, timings)
    assert actions == ["private-first"]
    assert sc._DEFERRED_PAPER_IDS == {"private-last"}
    assert timings["parts"] == {"kernel_candles": 1.0, "kernel_walk": 3.0}
    line = next(message for message in caplog.messages if message.startswith("Scan lanes (ordinary)"))
    assert "submit_headroom=+2.0s" in line
    assert "serial started=0/0" in line
    assert "pool started=1/2 item_sum=5.0s candles=1.0s enrich=0.5s walk=3.0s sim=2.0s" in line
    assert "private" not in line
    old = next(message for message in caplog.messages if message.startswith("Scan timings"))
    assert "exec_items=2pooled+0serial" in old
    assert "item_parts=kernel_candles:1.0s,kernel_walk:3.0s deferred=1 slowest=private-first:5.0s" in old


def test_expired_pool_reports_serial_work_without_identifiers(
    pool: list[str], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    from types import SimpleNamespace

    monkeypatch.setattr(sc, "time", SimpleNamespace(monotonic=lambda: 20.0))
    sc._SCAN_DEADLINE.set(17.0)
    live = [{"strategy_id": sid, "strategy": {"kind": "live"}} for sid in ("secret-a", "secret-b")]
    with caplog.at_level("INFO", logger=sc.log.name):
        actions = sc._apply_execution_actions(live + _rows(["secret-p"]), {}, {})
    assert actions == ["did secret-a", "did secret-b"]
    assert sc._DEFERRED_PAPER_IDS == {"secret-p"}
    line = next(message for message in caplog.messages if message.startswith("Scan lanes (ordinary)"))
    assert "submit_headroom=-3.0s" in line
    assert "serial started=2/2" in line and "pool started=0/1" in line
    assert "secret" not in line


def test_priority_and_unbudgeted_ordinary_lanes_are_distinct(
    pool: list[str], caplog: pytest.LogCaptureFixture,
) -> None:
    timings: dict = {"phase": "priority"}
    with caplog.at_level("INFO", logger=sc.log.name):
        assert sc._apply_execution_actions(_rows(["held"]), {}, timings) == ["did held"]
        timings["phase"] = "ordinary"
        assert sc._apply_execution_actions(_rows(["flat"]), {}, timings) == ["did flat"]
    lines = [line for line in caplog.messages if line.startswith("Scan lanes")]
    assert len(lines) == 2
    assert "(priority) submit_headroom=none" in lines[0]
    assert "(ordinary) submit_headroom=none" in lines[1]
    assert all("pool started=1/1" in line for line in lines)
    assert timings["pooled"] == 2


def test_overlapping_lanes_keep_actions_ordered_and_measure_separately(
    pool: list[str], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    from types import SimpleNamespace

    monkeypatch.setattr(sc, "time", SimpleNamespace(monotonic=lambda: 10.0))

    def apply(row: dict, equity: float, diagnostics: dict, parts: dict) -> list[str]:
        if row["strategy"]["kind"] == "paper":
            parts.update(kernel_candles=2.0, kernel_walk=4.0)
        else:
            parts.update(kernel_candles=7.0, kernel_walk=9.0, kernel_sim=5.0)
        return [row["strategy_id"]]

    monkeypatch.setattr(sc, "_apply_execution_action_item", apply)
    rows = _rows(["a", "b"]) + [{"strategy_id": "c", "strategy": {"kind": "live"}}]
    timings: dict = {}
    with caplog.at_level("INFO", logger=sc.log.name):
        assert sc._apply_execution_actions(rows, {}, timings) == ["c", "a", "b"]
    line = next(message for message in caplog.messages if message.startswith("Scan lanes (ordinary)"))
    assert "serial started=1/1 item_sum=0.0s candles=7.0s enrich=0.0s walk=9.0s sim=5.0s" in line
    assert "pool started=2/2 item_sum=0.0s candles=4.0s enrich=0.0s walk=8.0s sim=0.0s" in line
    assert timings["parts"] == {"kernel_candles": 11.0, "kernel_walk": 17.0}
