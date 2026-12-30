"""Check the closed-trade floor against real selection ledgers, including terminal marks."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from forven import db, research_contract
from forven.research_missions import declarations
from forven.research_missions import experiment_inputs as inputs, experiments, policy, queries, strategy_checks, worker
from forven.research_missions.models import MissionError
from forven.strategies import backtest
from tests.mission_experiment_candidate import seed_candidate
from tests.mission_helpers import act, enable, scalar, start
from tests.test_data_next_readiness import _stream, _write
from tests.test_data_next_readiness import consumer_index as consumer_index
from tests.test_data_next_readiness import lake_root as lake_root
from tests.test_research_mission_experiments import REQUEST


def test_weekly_sum_accounts_for_display_rounding_of_equity_and_return(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One legitimate six-bar trade lands near both rounding boundaries."""
    monkeypatch.setenv("FORVEN_BACKTEST_PROCESS_ISOLATION", "0")

    def single_trade(index: pd.DatetimeIndex, as_of: str) -> pd.DataFrame:
        bars = pd.DataFrame({
            "open": 100000., "high": 100500., "low": 99500., "close": 100000.,
            "volume": 100., "funding_rate": .00001,
        }, index=index)
        bars.attrs["forven_candle_source"] = {"symbol": inputs.MARKET, "venue": "synthetic", "as_of": as_of}
        k = inputs.EXECUTION_WARMUP + int(.7 * inputs.DEMO_BARS) + 20
        bars.at[index[k - 43], "close"] = 99750.
        bars.at[index[k - 4], "close"] = 100100.
        bars.at[index[k], "close"] = 100100.
        bars.at[index[k], "volume"] = 200.
        bars.at[index[k + 7], "open"] = 100135.15
        return bars

    monkeypatch.setattr(inputs, "_synthetic", single_trade)
    plan = experiments.prepare(**REQUEST)
    plan["declaration"] = declarations.declare(plan)
    report = experiments.execute(plan, expected_digest=experiments.plan_digest(plan), boundary=lambda: None)
    assert report["conclusion"] == "inconclusive"
    first = report["previews"][0]
    assert first["later"] == {"trades": 1, "marked_open": 0, "net_pct": -.01}
    weeks = first["facts"]["exit_week_pp"]
    assert list(weeks.values()) == [-.009468924]
    weeks[next(iter(weeks))] = -.009449
    with pytest.raises(inputs.ExperimentBlocked):
        strategy_checks.validate(first["facts"], first["later"])


def _selection(lake_root: Path, entries: int) -> None:
    """Space the volume spikes beyond the time stop, with one last-bar entry."""
    scope = inputs.resolve_inputs(market="BTC/USDT", timeframe="4h", source="local", as_of=policy.now())
    ticks = pd.date_range(pd.Timestamp(scope["start"]) - scope["warmup"] * inputs.STEP, scope["end"], freq="4h")
    prices = 25_000 + np.where(np.arange(-len(ticks), 0) % 2 == 0, 4., -3.).cumsum()
    opening = np.r_[prices[0], prices[:-1]]
    volume = np.full(len(ticks), 100)
    volume[-2 - np.arange(entries) * 10] = 200
    frame = pd.DataFrame({
        "timestamp": ticks, "open": opening, "high": np.maximum(opening, prices) + 10,
        "low": np.minimum(opening, prices) - 10, "close": prices, "volume": volume,
    })
    _write(lake_root / "ohlcv" / "BTC-USDT" / "4h.parquet", frame,
           meta={b"forven_source": b"binanceusdm", b"forven_market": b"perp"})
    _stream(lake_root, "funding/BTC-USDT/history.parquet", "funding_rate", ticks[0].floor("8h"),
            ticks[-1], freq="8h", value=.00001)


@pytest.mark.parametrize("phase2,closes", [(False, 29), (True, 0), (True, 29), (True, 30)])
def test_terminal_mark_keeps_value_but_cannot_qualify_for_handoff(
    lake_root: Path, monkeypatch: pytest.MonkeyPatch, closes: int, phase2: bool,
) -> None:
    enable(monkeypatch)
    monkeypatch.setenv("FORVEN_RESEARCH_PHASE2", "1" if phase2 else "0")
    monkeypatch.setenv("FORVEN_BACKTEST_PROCESS_ISOLATION", "0")
    monkeypatch.setattr(policy, "now", lambda: "2026-12-29T01:02:03.000000+00:00")
    monkeypatch.setattr(
        research_contract, "research_holdout_settings", lambda *_a, **_k: {"roll": "manual", "cutoff": "2026-01-01"},
    )
    monkeypatch.setattr("forven.research_holdout.unsealed", lambda *_a, **_k: pytest.fail("unexpected protected test"))
    monkeypatch.setattr("socket.socket.connect", lambda *_a, **_k: pytest.fail("unexpected transport"))
    _selection(lake_root, closes + 1)
    with db.get_db_immediate() as conn:
        sid = seed_candidate(conn, cutoff="2026-01-01T00:00:00+00:00")
    run = backtest.backtest_strategy
    ledgers = []

    def capture(**kwargs: Any) -> dict:
        result = run(**kwargs)
        ledgers.append(result)
        return result

    monkeypatch.setattr(backtest, "backtest_strategy", capture)
    mission = start(source="local", strategy_id=sid)
    assert worker.process_one()
    result = queries.detail(mission["id"])
    experiment, = result["experiments"]
    report = experiment["report"]
    assert report and len(ledgers) == 4, (result["state"], result["reason"], result["summary"])
    assert report["proposed"]["trades"] == closes and report["proposed"]["marked_open"] == 1
    assert report["control"]["trades"] >= 30 and report["difference_pp"] > 0
    if not phase2:
        assert not scalar("SELECT COUNT(*) FROM research_assessments")
        assert experiment["conclusion"] == "inconclusive" and report["reason"] == "insufficient_sample"
        assert result["state"] == "completed" and "handoff" not in result["allowed_actions"]
        with pytest.raises(MissionError):
            act(result, "handoff", reason="The sample is too small.")
        assert not scalar("SELECT COUNT(*) FROM gauntlet_workflows")
        return
    packet = json.loads(scalar("SELECT packet_json FROM research_assessments"))
    assert packet["check_version"] == 2
    checks = {row["code"]: row for row in packet["diagnostics"]}
    assert checks["sample"]["value"] == closes and checks["sample"]["unit"] == "closed trades"
    assert checks["sample"]["threshold"] == 30 and "marked open" in checks["sample"]["message"]
    assert checks["cost_stress"]["value"] == report["measurements"]["double_cost"]["difference_percentage_points"]["later"]
    for ledger, receipt, evidence in zip(ledgers, report["previews"], packet["evidence"], strict=True):
        assert evidence["facts"] == receipt["facts"]
        assert evidence["facts"]["first_affected_bar"] is None
        for period, key, metric in (("early", "is_trades", "in_sample"), ("later", "trades", "out_of_sample")):
            rows = ledger[key]
            marks = sum(row.get("open_at_end", False) for row in rows)
            net = round(ledger["metrics"][metric]["total_return_pct"] * 100, 6) if rows else None
            assert receipt[period] == evidence[period] == {
                "trades": len(rows) - marks, "marked_open": marks, "net_pct": net,
            }
        if receipt["scenario"] == "normal":
            assert "later_vs_market_and_trend" in receipt
            weeks = receipt["facts"]["exit_week_pp"]
            assert sum(weeks.values()) == pytest.approx(sum(r["pnl_usd"] for r in ledger["trades"]) / 100, abs=1e-7)
        else:
            assert "exit_week_pp" not in evidence["facts"]
    if closes < 30:
        assert experiment["conclusion"] == "inconclusive" and experiment["reason"] == "insufficient_sample"
        assert checks["sample"]["status"] == "unavailable"
        assert result["state"] == "completed" and "handoff" not in result["allowed_actions"]
        with pytest.raises(MissionError):
            act(result, "handoff", reason="The sample is too small.")
    else:
        assert checks["sample"]["status"] == "pass" and experiment["conclusion"] == "supported_in_scope"
        assert result["state"] == "awaiting_decision" and "handoff" in result["allowed_actions"]
    assert result["handoff"] is None
    assert scalar("SELECT COUNT(*) FROM gauntlet_workflows") == scalar("SELECT COUNT(*) FROM research_handoffs") == 0


@pytest.mark.parametrize("value", [-1, True, 1.0, 3, None])
def test_invalid_terminal_mark_count_is_rejected(value: object) -> None:
    with pytest.raises(inputs.ExperimentBlocked):
        experiments.classify({"trades": 30, "marked_open": value, "net_pct": .1}, {"trades": 35, "net_pct": .2})


def test_no_rows_and_only_terminal_valuations_have_distinct_returns() -> None:
    empty = {"trades": 0, "marked_open": 0, "net_pct": None}
    marked = {"trades": 0, "marked_open": 2, "net_pct": 0.}
    assert experiments.classify(empty, marked)["difference_pp"] is None
    assert experiments.classify(marked, marked)["difference_pp"] == 0.
    with pytest.raises(inputs.ExperimentBlocked):
        experiments.classify({**marked, "net_pct": None}, empty)
    plan = {"later_start": "2021-04-01T00:00Z", "end": "2021-05-14T20:00Z"}
    with pytest.raises(inputs.ExperimentBlocked, match="final week"):
        strategy_checks.check_weeks({"exit_week_pp": {"2021-04-05": 0.}}, plan, marked_open=2)


@pytest.mark.parametrize("marker", [{"open_at_end": True}, {"reason": "open_at_end"}, {"exit_reason": "open_at_end"}])
def test_only_terminal_valuations_are_valid(marker: dict) -> None:
    plan = {"start": "2020-01-01T00:00Z", "later_start": "2020-12-16T00:00Z", "end": "2021-05-14T20:00Z"}
    trade = {"entry_time": plan["later_start"], "exit_time": "2021-05-14T16:00Z", **marker}
    with pytest.raises(inputs.ExperimentBlocked):
        strategy_checks.trade_dates({"is_trades": [], "trades": [trade]}, plan)
