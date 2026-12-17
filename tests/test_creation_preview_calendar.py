"""Strategy authors may only inspect prices that precede independent confirmation."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from forven.agents import tools_backtesting as tools
from forven.agents.context import reset_tool_context, set_tool_context
from forven.agents.tools_core import _tool_get_local_ohlcv
from forven.db import get_db
from forven.gauntlet import tasks
from forven.gauntlet.preview import generation_calendar, selection_calendar
from forven.gauntlet.store import create_or_get_workflow
from forven.strategies.candidate_checks import check_candidate_trades
from forven.strategy_creation import observed_selection_end
from tests.test_candidate_trade_check import _strategy
from tests.test_forven_run_backtest_overrides import _insert_strategy, _run
from tests.test_gauntlet_research_calendar import CREATED, SEAL, SETTINGS

FAMILY = {"asset": "BTC", "timeframe": "4h", "strategy_type": "ema_cross", "params": {}}
SAVED = {"strategy_id": "S750", "dataset_id": "BTC/USDT-4h"}
BAR = timedelta(hours=4)


@pytest.fixture
def creation(forven_db: object, monkeypatch: pytest.MonkeyPatch) -> Iterator[datetime]:
    _strategy("S750", timeframe="4h")
    with get_db() as conn:
        conn.execute(
            "INSERT INTO agent_tasks(type,display_id,status,created_at) VALUES ('generate_strategies','T750','running',?)",
            (CREATED,),
        )
    monkeypatch.setattr("forven.research_contract.get_effective_research_settings", lambda: {
        "research_holdout": {"enabled": True, "roll": "manual", "cutoff": SEAL},
    })
    monkeypatch.setattr("forven.gauntlet.settings.build_settings_snapshot", lambda: SETTINGS)
    monkeypatch.setattr("forven.api_core.stage_backtest_duration_days", lambda k: 365 if k == "quick_screen" else 730)
    monkeypatch.setattr("forven.data.coverage_entry", lambda path: {"from": "2018-01-01"})
    monkeypatch.setattr(tools, "_persist_agent_backtest", lambda **kw: (False, None))
    monkeypatch.setattr(tools, "_check_backtesting_available", lambda: True)
    monkeypatch.setattr(tools, "_dataset_id_error", lambda _: None)
    tokens = set_tool_context("researcher", "T750")
    try:
        yield generation_calendar("BTC", "4h", created_at=CREATED).validation_not_before
    finally:
        reset_tool_context(tokens)


def test_same_selection_dates_across_intervals_except_unusable_series(
    creation: datetime, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow = {"created_at": CREATED, "settings_snapshot_json": json.dumps(SETTINGS)}
    intervals = ("15m", "1h", "4h", "1d")
    screens = [tasks._plan_screen(workflow, "BTC/USDT", tf, 365) for tf in intervals]
    assert creation == min(s.validation_not_before for s in screens)
    for tf, screen in zip(intervals, screens):
        assert selection_calendar("BTC", tf, created_at=CREATED) == screen
        assert generation_calendar("BTC", tf, created_at=CREATED).validation_not_before == creation
    # Shorter intraday histories push their own reserves later. Comparing
    # them with a mature daily market must still use its earlier cutoff.
    first_daily = "2018-01-01"
    monkeypatch.setattr("forven.data.coverage_entry", lambda path: {
        "from": first_daily if path.stem == "1d" else "2024-06-01",
    })
    intraday = min(tasks._plan_screen(workflow, "BTC/USDT", tf, 365).validation_not_before for tf in intervals[:-1])
    assert generation_calendar("BTC", "4h", created_at=CREATED).validation_not_before == creation < intraday
    # An untestable daily series must not erase usable intraday history.
    first_daily = "2026-01-01"
    revised = generation_calendar("BTC", "4h", created_at=CREATED)
    assert revised.validation_not_before == intraday


@pytest.mark.parametrize("tool", [
    "prices", "direct", "saved", "local_grid", "submitted_grid", "registration", "results", "verdict",
])
def test_an_earlier_backfill_cannot_relabel_previewed_bars_as_confirmation(
    creation: datetime, monkeypatch: pytest.MonkeyPatch, tool: str,
) -> None:
    first = "2024-07-01"
    monkeypatch.setattr("forven.data.coverage_entry", lambda path: {"from": first})
    boundary = generation_calendar("BTC", "4h", created_at=CREATED).validation_not_before
    assert boundary - creation == timedelta(days=511)
    last_open = (boundary - BAR).isoformat()
    with get_db() as conn:
        conn.execute("UPDATE strategies SET origin_task_id='T750' WHERE id='S750'")
        conn.execute(
            """INSERT INTO backtest_results(result_id,strategy_id,symbol,timeframe,result_type,end_date)
               VALUES ('old', 'S750', 'BTC/USDT', '4h', 'backtest', ?)""", (last_open,),
        )

    def measured(**kwargs: object) -> dict:
        assert kwargs["end_date"] == last_open
        return {"end_date": last_open, "metrics": {"total_trades": 40}}

    monkeypatch.setattr("forven.strategies.backtest.backtest_strategy", measured)
    monkeypatch.setattr("forven.strategies.optimizer.optimize_strategy", lambda **kw: {
        "best_params": {}, "best_fitness": .5, "wfa_verdict": "FAIL", "validated": False, "n_trials": 2,
    })
    monkeypatch.setattr("forven.data.dataset_ohlcv", lambda *a, **kw: {
        "symbol": "BTC/USDT", "timeframe": "4h", "row_count": 1, "data": [{"timestamp": last_open}],
    })
    monkeypatch.setattr("forven.backtesting.get_client", lambda: SimpleNamespace(
        run_backtest=measured, run_optimization=lambda **kw: {"status": "queued"},
        run_verdict=lambda **kw: {"summary": {"resolved_result_id": "old"}},
        get_results=lambda **kw: {"end": last_open},
    ))
    assert observed_selection_end("T750") is None
    if tool == "prices":
        assert json.loads(_tool_get_local_ohlcv("BTC", "4h"))["bars"]
    elif tool == "direct":
        json.loads(tools._tool_run_backtest(FAMILY))
    elif tool == "local_grid":
        json.loads(tools._tool_optimize_strategy(SAVED))
    elif tool == "registration":
        assert check_candidate_trades("S750").status == "ok"
    else:
        name = {"saved": "run_backtest", "submitted_grid": "run_optimization",
                "results": "get_results", "verdict": "run_verdict"}[tool]
        json.loads(tools._tool_backtesting("forven_" + name, {**SAVED, "result_id": "old"}))
    with get_db() as conn:
        conn.execute("UPDATE agent_tasks SET status='done' WHERE display_id='T750'")
    workflow = create_or_get_workflow(strategy_id="S750", created_by="pytest", settings_snapshot=SETTINGS)
    assert observed_selection_end("T750") == boundary
    assert tasks._prior_window_issue(workflow, generation_calendar("BTC", "4h", created_at=CREATED)) is None
    first = "2019-01-01"
    after = generation_calendar("BTC", "4h", created_at=CREATED)
    assert after.validation_not_before == creation
    hold = tasks._prior_window_issue(workflow, after)
    assert hold["status"] == "blocked_operator" and hold["reason_code"] == "prior_research_overlap"
    assert hold["merit"] is False


def test_generation_registration_and_local_prices_have_the_same_last_close(
    creation: datetime, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []

    def simulate(**kwargs: object) -> dict:
        calls.append(kwargs)
        return {"start_date": kwargs["start_date"], "end_date": kwargs["end_date"], "metrics": {
            "total_trades": 6, "in_sample": {"total_trades": 21}, "out_of_sample": {"total_trades": 6},
        }}

    monkeypatch.setattr("forven.strategies.backtest.backtest_strategy", simulate)
    preview = json.loads(tools._tool_run_backtest(FAMILY))
    registration = check_candidate_trades("S750")
    assert preview["total_trades"] == 6 and registration.status == "ok"
    assert registration.trades == preview["quick_screen_trades"] == 27
    for request in calls:
        assert request["as_of"] == CREATED
        assert request["regime_gate"] is False
        assert request["bars"] == 365 * 6
        assert request["start_date"] == (creation - timedelta(days=365)).isoformat()
        assert request["end_date"] == (creation - BAR).isoformat()
    assert len(calls) == 2

    def prices(symbol: str, timeframe: str, *, limit: int, before: datetime) -> dict:
        assert symbol == "BTC/USDT" and timeframe == "4h" and before == creation and limit == 8
        return {"symbol": symbol, "timeframe": timeframe, "row_count": 2,
                "data": [{"timestamp": t.isoformat()} for t in (creation - BAR, creation)]}

    monkeypatch.setattr("forven.data.dataset_ohlcv", prices)
    payload = json.loads(_tool_get_local_ohlcv("BTC", "4h", limit=8))
    assert payload["bars"] == [{"timestamp": (creation - BAR).isoformat()}]


def test_saved_generation_preview_matches_quick_screen_but_diagnostics_keep_their_settings(
    creation: datetime,
) -> None:
    _insert_strategy({"rsi_period": 14})
    _, calls = _run({"request_source": "agent_tool", "origin_task_id": "T750"})
    assert calls[0]["regime_gate"] is False and calls[0]["as_of"] == CREATED
    assert calls[0]["end_date"] == (creation - BAR).isoformat()
    _, manual = _run({"end": SEAL})
    assert manual[0]["regime_gate"] is True and manual[0]["end_date"] == SEAL


def test_candidate_uses_the_same_configured_default_leverage(
    creation: datetime, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with get_db() as conn:
        conn.execute("UPDATE strategies SET params='{}' WHERE id='S750'")
    calls = []
    monkeypatch.setattr("forven.api_core.get_settings", lambda: {"default_leverage": 1.25})
    monkeypatch.setattr("forven.strategies.backtest.backtest_strategy", lambda **kw: calls.append(kw) or {"error": "done"})
    check_candidate_trades("S750")
    assert calls[0]["leverage"] == 1.25


def test_dates_bars_and_revision_pin_only_narrow_creation_requests(
    creation: datetime, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []

    def simulate(**kwargs: object) -> dict:
        calls.append(kwargs)
        return {"end_date": kwargs["end_date"], "metrics": {"total_trades": 30}}

    monkeypatch.setattr("forven.strategies.backtest.backtest_strategy", simulate)
    client = SimpleNamespace(run_backtest=simulate)
    monkeypatch.setattr("forven.backtesting.get_client", lambda: client)
    monkeypatch.setattr("forven.api_core.get_settings", lambda: {"backtest_fee_bps": 7.5, "backtest_slippage_bps": 5})
    start = (creation - BAR * 500).isoformat()
    tools._tool_run_backtest({**FAMILY, "bars": 300, "as_of": "2040-01-01"})
    saved_preview = json.loads(tools._tool_backtesting("forven_run_backtest", {
        **SAVED, "parameters": {"start": start, "end": SEAL, "bars": 700, "slippage_bps": 8},
    }))
    assert saved_preview["quick_screen_trades"] == 30
    tools._tool_run_backtest({**FAMILY, "bars": 100, "end_date": start})
    assert [(k["start_date"], k["end_date"], k["bars"]) for k in calls] == [
        ((creation - BAR * 300).isoformat(), (creation - BAR).isoformat(), 300),
        (start, (creation - BAR).isoformat(), 500),
        ((creation - BAR * 599).isoformat(), start, 100),
    ]
    assert calls[0]["as_of"] == CREATED and calls[1]["timeframe"] == "4h"
    assert (calls[1]["fee_bps"], calls[1]["slippage_bps"]) == (7.5, 8)
    for invalid in (creation.isoformat(), "not-a-date"):
        assert "earlier start" in tools._tool_run_backtest({**FAMILY, "start_date": invalid, "end_date": SEAL})
    assert len(calls) == 3


def test_unverified_generation_output_never_becomes_feedback(
    creation: datetime, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("forven.strategies.backtest.backtest_strategy", lambda **kw: {
        "end_date": kw["end_date"], "metrics": {"end_date": SEAL, "total_trades": 777},
    })
    monkeypatch.setattr(tools, "_persist_agent_backtest", lambda **kw: pytest.fail("published a late preview"))
    assert "exceed" in tools._tool_run_backtest(FAMILY)
    assert check_candidate_trades("S750").status == "unavailable"
    monkeypatch.setattr("forven.research_contract.get_effective_research_settings", lambda: {
        "research_holdout": {"enabled": True, "roll": "manual", "cutoff": "not-a-date"},
    })
    monkeypatch.setattr("forven.strategies.backtest.backtest_strategy", lambda **kw: pytest.fail("undated fallback"))
    assert "cutoff" in tools._tool_run_backtest(FAMILY)
    assert check_candidate_trades("S750").status == "unavailable"


def test_generation_optimizers_use_the_same_market_and_boundary(
    creation: datetime, monkeypatch: pytest.MonkeyPatch,
) -> None:
    jobs = []

    def optimize(**kwargs: object) -> dict:
        jobs.append(kwargs)
        return {"error": "done"}

    monkeypatch.setattr("forven.strategies.optimizer.optimize_strategy", optimize)
    monkeypatch.setattr("forven.backtesting.get_client", lambda: SimpleNamespace(run_optimization=optimize))
    tools._tool_optimize_strategy({"strategy_id": SAVED["strategy_id"]})
    tools._tool_backtesting("forven_run_optimization", SAVED)
    assert jobs[0]["end_date"] == jobs[1]["end"] == (creation - BAR).isoformat()
    assert jobs[0]["timeframe"] == jobs[1]["timeframe"] == "4h"
    assert jobs[1]["symbol"] == "BTC/USDT"


def test_result_and_verdict_lookups_do_not_reopen_reserved_dates(
    creation: datetime, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with get_db() as conn:
        for rid, end in (("earlier", creation - BAR), ("later", creation)):
            conn.execute(
                """INSERT INTO backtest_results(result_id,strategy_id,symbol,timeframe,result_type,end_date)
                   VALUES (?, 'S750', 'BTC/USDT', '4h', 'backtest', ?)""", (rid, end.isoformat()),
            )
    client = SimpleNamespace(
        get_results=lambda **kw: {"result_id": kw["result_id"], "end": (creation - BAR).isoformat()},
        run_verdict=lambda **kw: {"summary": {"resolved_result_id": "later"}, "total_trades": 777},
    )
    monkeypatch.setattr("forven.backtesting.get_client", lambda: client)
    monkeypatch.setattr(tools, "_persist_agent_verdict", lambda *a: pytest.fail("published a late result"))
    assert "independent confirmation" in tools._tool_backtesting("forven_get_results", {"result_id": "later"})
    assert "earlier" in tools._tool_backtesting("forven_get_results", {"result_id": "earlier"})
    client.get_results = lambda **kw: {"result_id": kw["result_id"], "end": SEAL, "total_trades": 777}
    assert "independent confirmation" in tools._tool_backtesting("forven_get_results", {"result_id": "earlier"})
    assert "independent confirmation" in tools._tool_backtesting("forven_run_verdict", SAVED)
    client.run_verdict = lambda **kw: {"summary": {"resolved_result_id": "earlier"}}
    verdict = json.loads(tools._tool_backtesting("forven_run_verdict", SAVED))
    assert verdict["persisted_strategy_metrics"] is False


def test_non_creation_diagnostics_keep_the_explicit_window(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    requested = {"start_date": "2025-01-01", "end_date": "2026-01-01", "bars": 400, "as_of": CREATED}
    calls = []
    monkeypatch.setattr("forven.strategies.backtest.backtest_strategy", lambda **kw: calls.append(kw) or {"error": "done"})
    tools._tool_run_backtest({**FAMILY, **requested})
    assert {key: calls[0][key] for key in requested} == requested
