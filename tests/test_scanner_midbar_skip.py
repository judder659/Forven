"""Tests for Phase 4 mid-bar skipping of flat higher-timeframe paper strategies
and scanner_signal_results default retention."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from forven import maintenance, scanner as sc, settings_apply
from forven.strategies import registry as registry_mod


def _install_scan_stubs(
    monkeypatch: pytest.MonkeyPatch,
    *,
    strategies: dict[str, dict],
    clock_ts: list[float],
    open_ids: set[str] | None = None,
    skip_enabled: bool = True,
    high_activity: bool = False,
    defer_on_apply: set[str] | None = None,
) -> dict[str, list]:
    """Wire lightweight stubs around ``sc._run_scan_impl`` and return recorded calls."""
    recorded: dict[str, list] = {"matrix": [], "apply": []}
    current_open = open_ids if open_ids is not None else set()

    monkeypatch.setattr(
        sc,
        "get_now",
        lambda: datetime.fromtimestamp(clock_ts[0], tz=timezone.utc),
    )
    monkeypatch.setattr(sc, "_load_deployed_strategies", lambda: dict(strategies))
    monkeypatch.setattr(sc, "_open_position_strategy_ids", lambda: set(current_open))
    monkeypatch.setattr(sc, "_scanner_execution_enabled", lambda: True)
    monkeypatch.setattr(
        sc,
        "_scanner_bool_setting",
        lambda name, default=False: skip_enabled if name == "scanner_skip_flat_paper_midbar" else default,
    )
    monkeypatch.setattr(sc, "_paper_test_mode_enabled", lambda: False)
    monkeypatch.setattr(sc, "_paper_test_bypass_gates_enabled", lambda: False)
    monkeypatch.setattr(sc, "_paper_test_high_activity_enabled", lambda: high_activity)
    monkeypatch.setattr(sc, "_paper_stage_local_execution_only_enabled", lambda: True)
    monkeypatch.setattr(sc, "ensure_db_initialized", lambda: None)
    monkeypatch.setattr(sc, "sync_from_trades", lambda: None)
    monkeypatch.setattr(sc, "_load_live_price_cache", lambda: ({}, None))
    monkeypatch.setattr(sc, "_scan_trade_summary", lambda: (0, 0, 0.0))
    monkeypatch.setattr(sc, "kv_get", lambda key, default=None: default)
    monkeypatch.setattr(sc, "kv_set", lambda *a, **k: None)
    monkeypatch.setattr(sc, "log_activity", lambda *a, **k: None)
    monkeypatch.setattr(registry_mod, "discover", lambda: None)
    monkeypatch.setattr(registry_mod, "get_active", lambda: {})

    import forven.regime as regime_mod

    monkeypatch.setattr(regime_mod, "detect_regime", lambda _asset: (_ for _ in ()).throw(RuntimeError("off")))

    def fake_matrix(strats: dict[str, dict], *args: object, **kwargs: object) -> tuple[dict, list]:
        sids = sorted(strats)
        recorded["matrix"].append(sids)
        signals = {sid: {"price": 100.0, "entry_signal": False, "exit_signal": False} for sid in sids}
        rows = [{"strategy_id": sid, "strategy": strats[sid], "signal": signals[sid]} for sid in sids]
        return signals, rows

    def fake_apply(rows: list[dict], diagnostics: dict | None = None) -> list[str]:
        sids = [str(r["strategy_id"]) for r in rows]
        recorded["apply"].append(sids)
        timings = sc._SCAN_EXEC_TIMINGS.get()
        if isinstance(timings, dict):
            timings.setdefault("pooled", 0)
            timings.setdefault("serial", 0)
            timings.setdefault("serial_s", 0.0)
            timings.setdefault("item_s", 0.0)
        if defer_on_apply is not None:
            sc._DEFERRED_PAPER_IDS.clear()
            sc._DEFERRED_PAPER_IDS.update(defer_on_apply)
        return []

    monkeypatch.setattr(sc, "_evaluate_signal_matrix", fake_matrix)
    monkeypatch.setattr(sc, "_apply_execution_actions", fake_apply)
    return recorded


@pytest.fixture(autouse=True)
def _reset_midbar_state() -> None:
    sc._clear_paper_flat_bar_bucket()
    sc._DEFERRED_PAPER_IDS.clear()
    yield
    sc._clear_paper_flat_bar_bucket()
    sc._DEFERRED_PAPER_IDS.clear()


def test_flat_4h_paper_runs_then_skips_same_bar_then_runs_next_bar(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bar_start = 1_700_006_400.0  # exact 4h multiple (14400 * 118056)
    clock = [bar_start + 300.0]  # 00:05 into bar
    strategies = {"P-4H": {"asset": "BTC", "stage": "paper", "timeframe": "4h"}}
    calls = _install_scan_stubs(monkeypatch, strategies=strategies, clock_ts=clock)

    # 1. First scan after restart evaluates and records bucket.
    sc._run_scan_impl(execute_positions=True)
    assert calls["matrix"] == [["P-4H"]]
    assert sc._PAPER_FLAT_BAR_BUCKET == {"P-4H": ("4h", int(clock[0] // 14400))}

    # 2. Second scan inside the same 4h bar skips evaluation and logs midbar_skipped=1.
    clock[0] = bar_start + 600.0
    calls["matrix"].clear()
    calls["apply"].clear()
    with caplog.at_level("INFO", logger=sc.log.name):
        sc._run_scan_impl(execute_positions=True)
    assert calls["matrix"] == []
    assert calls["apply"] == [[]]
    timing_lines = [m for m in caplog.messages if m.startswith("Scan timings")]
    assert any("midbar_skipped=1" in line for line in timing_lines)

    # 3. Third scan after crossing the 4h bar boundary re-evaluates and updates bucket.
    clock[0] = bar_start + 14400.0 + 60.0
    calls["matrix"].clear()
    sc._run_scan_impl(execute_positions=True)
    assert calls["matrix"] == [["P-4H"]]
    assert sc._PAPER_FLAT_BAR_BUCKET == {"P-4H": ("4h", int(clock[0] // 14400))}


def test_live_probation_and_manage_live_exits_only_never_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [1_700_006_400.0 + 300.0]
    strategies = {
        "L-FLAT": {"asset": "BTC", "stage": "live_graduated", "timeframe": "4h"},
        "L-OPEN": {"asset": "ETH", "stage": "live", "timeframe": "4h"},
        "PROB": {"asset": "SOL", "stage": "probation", "timeframe": "4h"},
        "EXIT-ONLY": {"asset": "BTC", "stage": "paper", "timeframe": "4h", "manage_live_exits_only": True},
    }
    calls = _install_scan_stubs(monkeypatch, strategies=strategies, clock_ts=clock, open_ids={"L-OPEN"})

    sc._run_scan_impl(execute_positions=True)
    clock[0] += 300.0
    calls["matrix"].clear()
    sc._run_scan_impl(execute_positions=True)

    evaluated = {sid for batch in calls["matrix"] for sid in batch}
    assert evaluated == {"L-FLAT", "L-OPEN", "PROB", "EXIT-ONLY"}
    assert sc._PAPER_FLAT_BAR_BUCKET == {}


def test_open_position_paper_strategy_never_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [1_700_006_400.0 + 300.0]
    strategies = {
        "P-OPEN": {"asset": "BTC", "stage": "paper", "timeframe": "4h"},
        "P-FLAT": {"asset": "ETH", "stage": "paper", "timeframe": "4h"},
    }
    # Pre-seed both in the same bar bucket to verify open position bypasses even a warm bucket.
    bucket = int(clock[0] // 14400)
    sc._PAPER_FLAT_BAR_BUCKET["P-OPEN"] = ("4h", bucket)
    sc._PAPER_FLAT_BAR_BUCKET["P-FLAT"] = ("4h", bucket)

    calls = _install_scan_stubs(monkeypatch, strategies=strategies, clock_ts=clock, open_ids={"P-OPEN"})
    sc._run_scan_impl(execute_positions=True)

    evaluated = {sid for batch in calls["matrix"] for sid in batch}
    assert evaluated == {"P-OPEN"}


def test_deferred_paper_strategy_never_skipped_and_deferred_run_not_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [1_700_006_400.0 + 300.0]
    strategies = {
        "P-DEF": {"asset": "BTC", "stage": "paper", "timeframe": "4h"},
        "P-OK": {"asset": "ETH", "stage": "paper", "timeframe": "4h"},
    }
    # First scan defers P-DEF; P-OK finishes cleanly.
    calls = _install_scan_stubs(
        monkeypatch,
        strategies=strategies,
        clock_ts=clock,
        defer_on_apply={"P-DEF"},
    )
    sc._run_scan_impl(execute_positions=True, time_budget_seconds=10.0)
    assert "P-OK" in sc._PAPER_FLAT_BAR_BUCKET
    assert "P-DEF" not in sc._PAPER_FLAT_BAR_BUCKET

    # Even if P-DEF somehow has a warm bucket, membership in _DEFERRED_PAPER_IDS forces evaluation.
    bucket = int(clock[0] // 14400)
    sc._PAPER_FLAT_BAR_BUCKET["P-DEF"] = ("4h", bucket)
    clock[0] += 300.0
    calls["matrix"].clear()
    calls2 = _install_scan_stubs(
        monkeypatch,
        strategies=strategies,
        clock_ts=clock,
        defer_on_apply=set(),
    )
    sc._run_scan_impl(execute_positions=True, time_budget_seconds=60.0)
    evaluated = {sid for batch in calls2["matrix"] for sid in batch}
    assert evaluated == {"P-DEF"}
    assert sc._PAPER_FLAT_BAR_BUCKET["P-DEF"] == ("4h", bucket)


def test_sub_hourly_flat_paper_never_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [1_700_006_400.0 + 60.0]
    strategies = {
        "P-5M": {"asset": "BTC", "stage": "paper", "timeframe": "5m"},
        "P-15M": {"asset": "ETH", "stage": "paper", "timeframe": "15m"},
        "P-30M": {"asset": "SOL", "stage": "paper", "timeframe": "30m"},
        "P-1H": {"asset": "BTC", "stage": "paper", "timeframe": "1h"},
    }
    calls = _install_scan_stubs(monkeypatch, strategies=strategies, clock_ts=clock)

    sc._run_scan_impl(execute_positions=True)
    clock[0] += 60.0
    calls["matrix"].clear()
    sc._run_scan_impl(execute_positions=True)

    evaluated = {sid for batch in calls["matrix"] for sid in batch}
    assert evaluated == {"P-5M", "P-15M", "P-30M"}


def test_setting_flag_false_disables_midbar_skip(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [1_700_006_400.0 + 300.0]
    strategies = {"P-4H": {"asset": "BTC", "stage": "paper", "timeframe": "4h"}}
    calls = _install_scan_stubs(monkeypatch, strategies=strategies, clock_ts=clock, skip_enabled=False)

    sc._run_scan_impl(execute_positions=True)
    clock[0] += 300.0
    sc._run_scan_impl(execute_positions=True)

    assert calls["matrix"] == [["P-4H"], ["P-4H"]]


def test_signal_only_scan_does_not_skip_or_record(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [1_700_006_400.0 + 300.0]
    strategies = {"P-4H": {"asset": "BTC", "stage": "paper", "timeframe": "4h"}}
    calls = _install_scan_stubs(monkeypatch, strategies=strategies, clock_ts=clock)

    sc._run_scan_impl(execute_positions=False)
    clock[0] += 300.0
    sc._run_scan_impl(execute_positions=False)

    assert calls["matrix"] == [["P-4H"], ["P-4H"]]
    assert sc._PAPER_FLAT_BAR_BUCKET == {}


def test_stale_bucket_entries_are_evicted(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [1_700_006_400.0 + 300.0]
    sc._PAPER_FLAT_BAR_BUCKET["RETIRED"] = ("4h", int(clock[0] // 14400))
    strategies = {"P-4H": {"asset": "BTC", "stage": "paper", "timeframe": "4h"}}
    _install_scan_stubs(monkeypatch, strategies=strategies, clock_ts=clock)

    sc._run_scan_impl(execute_positions=True)
    assert "RETIRED" not in sc._PAPER_FLAT_BAR_BUCKET
    assert "P-4H" in sc._PAPER_FLAT_BAR_BUCKET


def test_retention_and_midbar_setting_defaults() -> None:
    assert maintenance.DEFAULT_RETENTION_DAYS["retention_scanner_results_days"] == 7
    assert settings_apply._DEFAULT_PIPELINE_SETTINGS["retention_scanner_results_days"] == 7
    assert maintenance._resolve_retention({})["retention_scanner_results_days"] == 7
    assert maintenance._resolve_retention({"retention_scanner_results_days": 14})["retention_scanner_results_days"] == 14
    assert settings_apply._DEFAULT_SETTINGS_PAYLOAD["scanner_skip_flat_paper_midbar"] is True
