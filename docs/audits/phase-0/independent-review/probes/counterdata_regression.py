"""Disposable counterchecks of public submissions, dated quick screens, and default paper review."""
import json
from pathlib import Path
import shutil
from typing import Any, NoReturn
import pytest
import numpy as np
import pandas as pd

from forven import data, data_manager, policy
from forven.config import repo_results_dir
from forven.db import get_db
from forven.gauntlet import engine, portfolio_fit, settings, store, tasks, worker
from forven.strategies import backtest, registry
from forven.strategies.builtin.rsi_momentum import RSIMomentumStrategy
from tests.test_portfolio_fit_evidence import _comparison_workflow, _admit

pytestmark = [pytest.mark.gate_plan_defaults, pytest.mark.dsr_gate_default]


def deny(*args: Any, **kwargs: Any) -> NoReturn:
    pytest.fail("Unexpected network attempt or strategy mutation")


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch, forven_db: Path, tmp_path: Path) -> None:
    for n in ("socket.socket.connect", "socket.socket.sendto", "socket.socket.connect_ex",
              "socket.create_connection", "socket.getaddrinfo"):
        monkeypatch.setattr(n, deny)
    monkeypatch.setattr(data, "DATA_DIR", tmp_path / "ohlcv")
    monkeypatch.setenv("FORVEN_DATA_DIR", str(tmp_path / "ohlcv"))
    monkeypatch.setattr(data, "submit_ingestion", deny)
    monkeypatch.setattr(backtest, "_run_remote_backtest", deny)
    monkeypatch.setattr(backtest, "_sync_strategy_metrics_and_promote_if_eligible", deny)
    monkeypatch.setattr(data_manager.data_manager, "enrich", lambda frame, *a, **kw: frame)
    monkeypatch.setattr(backtest, "_enrich_with_market_data",
                        lambda frame, *a, **kw: frame.assign(funding_rate=0.0))
    registry.discover(include_custom=False)
    monkeypatch.setitem(registry._TYPE_MAP, "rsi_momentum", RSIMomentumStrategy)


def _candidate() -> None:
    with get_db() as conn:
        conn.execute("""INSERT INTO strategies(id,name,symbol,timeframe,type,stage,status,params)
                     VALUES ('A','A','BTC/USDT','1h','rsi_momentum','quick_screen','quick_screen','{"ema_fast":3,"ema_slow":6}')""")


def _bars(count: int) -> pd.DataFrame:
    from forven.research_contract import research_read_cutoff
    end = pd.Timestamp(research_read_cutoff()) - pd.Timedelta(hours=1)
    times = pd.date_range(end=end, periods=count, freq="1h")
    price = 100 + 4 * np.sin(np.arange(count) / 6)
    return pd.DataFrame(dict(timestamp=times, open=price, high=price + 1, low=price - 1, close=price + 0.1, volume=18.0))


def test_dated_gauntlet_backfill(monkeypatch: pytest.MonkeyPatch) -> None:
    from forven import api_core
    _candidate()
    series = _bars(24 * 2800)
    snapshot = settings.build_settings_snapshot()
    days = api_core.stage_backtest_duration_days("quick_screen")
    calendar = tasks._plan_screen({"created_at": pd.Timestamp.now(tz="UTC").isoformat(),
                                   "settings_snapshot_json": json.dumps(snapshot)}, "BTC/USDT", "1h", days)
    window = calendar.screen_window("1h", days)
    gap = pd.Timestamp(window["end"]) - pd.Timedelta(hours=51)
    assert int((series.timestamp == gap).sum()) == 1
    data.save_parquet(series.loc[series.timestamp != gap].reset_index(drop=True), "BTC/USDT", "1h")
    wf = store.create_or_get_workflow(strategy_id="A", settings_snapshot=snapshot)
    attempt = engine.claim_next_step(wf["id"])
    assert attempt["step_key"] == "quick_screen", attempt
    pin = tasks._workflow_as_of(wf)
    assert pin == wf["created_at"]
    assert tasks._plan_screen(wf, "BTC/USDT", "1h", days).screen_window("1h", days) == window
    assert tasks._data_quality_block("BTC/USDT", "1h", days, **window) is None

    def run() -> tuple[int, float, str, str]:
        with worker.validation_attempt(attempt):
            result = tasks.run_quick_screen(wf, attempt)
        assert result["status"] == "passed", result
        assert result["research_calendar"] == calendar.as_dict()
        with get_db() as conn:
            row = conn.execute("SELECT * FROM backtest_results WHERE result_id=?", (result["result_id"],)).fetchone()
        cfg, metrics = json.loads(row["config_json"]), json.loads(row["metrics_json"])
        assert cfg["as_of"] == pin and cfg["start"] == calendar.screen_window("1h", result["window_days"])["start"] and cfg["end"] == window["end"]
        assert not cfg.get("offline_example") and not cfg.get("what_if")
        assert metrics["funding_complete"]
        return metrics["total_trades"], metrics["total_return_pct"], metrics["end_date"], cfg["data_identity"]["checksum"]

    before = run()
    # The result was stored. Simulate losing the worker before its step outcome was committed.
    from datetime import datetime, timedelta, tzinfo

    class Later(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return datetime.now(tz) + timedelta(minutes=32)

    with monkeypatch.context() as clock:
        clock.setattr(engine, "datetime", Later)
        assert engine.recover_stale_running_steps()["blocked_runtime"] == 1
    queued = engine.retry_step(attempt["id"])
    assert queued["status"] == "queued"
    attempt = engine.claim_next_step(wf["id"])
    assert attempt["step_key"] == "quick_screen" and attempt["attempt_count"] == 2
    series.loc[series.timestamp == gap, ['open', 'high', 'low', 'close']] = [106., 108., 104., 107.]
    data.save_parquet(series, "BTC/USDT", "1h")
    after = run()
    assert before[3] != after[3]
    assert before[2] == after[2]
    assert before[:2] == after[:2], (pin, gap.isoformat(), before, after)


def test_manual_as_of() -> None:
    from forven import api_core
    _candidate()
    series = _bars(600)
    pin = series.timestamp.iloc[500] + pd.Timedelta(minutes=30)
    body = api_core.BacktestSubmitBody(strategy_id="A", symbol="BTC/USDT", timeframe="1h",
                                      start=series.timestamp.iloc[0].isoformat(), as_of=pin.isoformat(), params={"rsi_period":15},
                                      end=series.timestamp.iloc[-1].isoformat())

    def run() -> str:
        result = api_core.post_backtest_submit(body, skip_auto_trash=True)
        assert result["status"] == "succeeded"
        with get_db() as conn:
            row = conn.execute("SELECT * FROM backtest_results WHERE result_id=?", (result["result_id"],)).fetchone()
        cfg = json.loads(row["config_json"])
        assert cfg["as_of"] == pin.isoformat() and not cfg.get("offline_example")
        return row["end_date"]

    data.save_parquet(series.iloc[:500], "BTC/USDT", "1h")
    before = run()
    assert pd.Timestamp(before) == series.timestamp.iloc[499]
    data.save_parquet(series, "BTC/USDT", "1h")
    after = run()
    assert pd.Timestamp(after) + pd.Timedelta(hours=1) <= pin, (before, pin.isoformat(), after)


def test_default_paper_review() -> None:
    _comparison_workflow()
    _admit("C", asset="SOL")
    with get_db() as conn:
        conn.execute("UPDATE backtest_results SET metrics_json=json_set(metrics_json,'$.avg_trade_pct',.003)")
    cfg = policy.load_pipeline_config()
    assert cfg["paper_door"]["mode"] == "research"
    before = policy.paper_evidence_status("A", cfg)
    assert before.blocker and before.blocker[1] == "redundant_correlated_twin"
    root = repo_results_dir()
    shutil.copyfile(root / "approved-B_equity.json", root / "approved-C_equity.json")
    after = policy.paper_evidence_status("A", cfg)
    with get_db() as conn:
        assert not portfolio_fit.paper_comparison_current(conn, "A", before.receipt)
        current = portfolio_fit.paper_comparison_current(conn, "A", after.receipt)
    assert after.receipt["checks"]["portfolio_correlation"]["enforced"]
    assert before.receipt["peer_result_ids"] == after.receipt["peer_result_ids"]
    assert after.blocker and not current, (after.portfolio["verdict"], after.portfolio["max_peer_corr"], current)


def test_generated_results_paper_review() -> None:
    """Use full, unedited simulated returns, accepted-paper peer fixtures and the shipped door."""
    from forven.backtest_api import _persist_backtest_result_row, _write_backtest_result_artifacts

    _comparison_workflow()
    _admit("C", asset="SOL")
    params = {"ema_fast": 3, "ema_slow": 6}
    for sid, asset, phase in [("A", "ETH", 0), ("B", "BTC", 17), ("C", "SOL", 0)]:
        rid = f"approved-{sid}"
        series = _bars(24 * 111)
        price = 100 + 4 * np.sin((np.arange(len(series)) + phase) / 6)
        series = series.assign(open=price, high=price + 1, low=price - 1, close=price + .1)
        data.save_parquet(series, f"{asset}/USDT", "1h")
        with get_db() as conn:
            conn.execute("UPDATE strategies SET timeframe='1h', symbol=?, params=? WHERE id=?",
                         (f"{asset}/USDT", json.dumps(params), sid))
        report = backtest.backtest_strategy(
            sid, asset, "rsi_momentum", params, bars=24 * 100, timeframe="1h",
            start_date=series.timestamp.iloc[-24*100].isoformat(), end_date=series.timestamp.iloc[-1].isoformat(),
            whole_window=True, regime_gate=False, sync_strategy_state=False, persist_legacy_run=False,
        )
        assert "error" not in report, report.get("error")
        m = report["metrics"]
        assert m["funding_complete"] and m["total_trades"] >= 20 and m["avg_trade_pct"] > .0013
        _persist_backtest_result_row(
            result_id=rid, strategy_id=sid, result_type="backtest", symbol=f"{asset}/USDT", timeframe="1h",
            metrics=m, config={"status":"succeeded", "whole_window": True}, start_date=report["start_date"],
            end_date=report["end_date"],
        )
        _write_backtest_result_artifacts(rid, "", report["trades"], equity_curve=report["equity_curve"])
        if sid != "A":
            acceptance = {"verified":True,"contract":m["execution_contract"],"result_id":rid}
            with get_db() as conn:
                conn.execute("UPDATE strategy_events SET details_json=? WHERE strategy_id=?",
                             (json.dumps({"execution_validation":acceptance}), sid))
    cfg = policy.load_pipeline_config()
    before = policy.paper_evidence_status("A", cfg)
    assert before.blocker and before.blocker[1] == "redundant_correlated_twin", (before.blocker, before.portfolio)
    root = repo_results_dir()
    shutil.copyfile(root / "approved-B_equity.json", root / "approved-C_equity.json")
    after = policy.paper_evidence_status("A", cfg)
    with get_db() as conn:
        assert not portfolio_fit.paper_comparison_current(conn, "A", before.receipt)
        current = portfolio_fit.paper_comparison_current(conn, "A", after.receipt)
    assert after.blocker and not current, (before.portfolio["max_peer_corr"], after.portfolio["verdict"],
                                          after.portfolio["max_peer_corr"], current)
