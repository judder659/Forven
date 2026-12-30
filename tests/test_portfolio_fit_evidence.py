"""Synthetic paper ledgers and accepted evidence for the portfolio read paths."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from forven import shared_pool
from forven.config import repo_results_dir
from forven.db import get_db
from forven.gauntlet import portfolio_fit as pf
from forven.strategies.builtin.rsi_momentum import RSIMomentumStrategy
from tests.test_promotion_execution_contract import _contract


@pytest.fixture
def results(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from forven.strategies import registry

    registry.discover(include_custom=False)
    monkeypatch.setitem(registry._TYPE_MAP, "rsi_momentum", RSIMomentumStrategy)
    path = repo_results_dir()
    path.mkdir(parents=True, exist_ok=True)
    return path


def _ledger(days: int, *, sign: int = 1) -> list[dict]:
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    return [
        {"timestamp": str(start + timedelta(days=i)), "initial_equity": 10000.0,
         "equity": 10000.0 + sign * (i % 3) * 10}
        for i in range(days + 1)
    ]


def _admit(sid: str, days: int = 60, *, sign: int = 1, sharpe: float = 0.0, asset: str = "ETH") -> dict:
    from forven.backtest_api import _persist_backtest_result_row, _write_backtest_result_artifacts

    rid = f"approved-{sid}"
    points = _ledger(days, sign=sign)
    dates = {"start_date": points[0]["timestamp"], "end_date": points[-1]["timestamp"]}
    cfg = _contract(timeframe="1d", asset=asset)
    symbol = f"{asset}/USDT"
    metrics = {"total_trades": 1, "sharpe": sharpe, "execution_contract": cfg, **dates}
    with get_db() as conn:
        conn.execute(
            """INSERT INTO strategies(id,name,symbol,timeframe,type,stage,status,params,metrics)
               VALUES (?,?,?,'1d','rsi_momentum','paper','paper','{}','{"sharpe":99}')
               ON CONFLICT(id) DO UPDATE SET symbol=excluded.symbol, timeframe=excluded.timeframe,
                   type=excluded.type, params=excluded.params""", (sid, sid, symbol)
        )
        conn.execute(
            """INSERT INTO strategy_events(strategy_id,from_state,to_state,actor,details_json)
               VALUES (?,'gauntlet','paper','system',?)""",
            (sid, json.dumps({"execution_validation": {"verified": True, "contract": cfg, "result_id": rid}})),
        )
    _persist_backtest_result_row(
        result_id=rid, strategy_id=sid, result_type="backtest", symbol=symbol, timeframe="1d",
        metrics=metrics, config={"status": "succeeded", "job_id": f"job-{sid}"}, **dates,
    )
    _write_backtest_result_artifacts(
        rid, "", [{"entry_time": dates["start_date"], "exit_time": dates["end_date"],
                   "direction": "long", "pnl_pct": 0.0}],
        equity_curve=points, equity_curve_full=points[::5],
    )
    return metrics


def test_unmeasured_pairs_never_earn_uplift_or_erase_measured_reduction(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle = {"returns": {"A": {1: 0.1}, "B": {1: 0.2}}, "pairwise_corr": {("A", "B"): .8}}
    monkeypatch.setattr(pf, "_build_cohort_bundle", lambda ids: bundle)
    cfg = {"live_allocator": "pool"}
    basis, info = shared_pool.dynamic_sizing_amount(1000, "A", ["C"], settings=cfg)
    assert basis == Decimal("200") and info["open_peers_matched"] == 0
    assert info["open_peers_total"] == 1
    measured, _ = shared_pool.dynamic_sizing_amount(1000, "A", ["B"], settings=cfg)
    partial, info = shared_pool.dynamic_sizing_amount(1000, "A", ["B", "C"], settings=cfg)
    assert partial == measured == Decimal("178.58")
    assert info["open_peers_matched"] == 1 and info["open_peers_total"] == 2
    assert info["reason"] == "partial_peer_coverage"
    for rho in [float("nan"), 2.0, -3.0, None, 0.01]:
        bundle["pairwise_corr"][("A", "B")] = rho
        assert pf.open_book_correlation_multiplier("A", ["B", "C"])["multiplier"] <= 1


def test_bound_result_beats_wrong_run_and_unrelated_summary(results: Path) -> None:
    _admit("A")
    with get_db() as conn:
        conn.execute("""INSERT INTO backtest_results(strategy_id,result_id,result_type,metrics_json,config_json,symbol)
            VALUES ('A','unrelated','backtest','{"total_trades":999,"sharpe":87}','{"what_if":true}','BTC/USDT')""")
        (results / "unrelated_equity_full.json").write_text(json.dumps(_ledger(90)))
        item = pf._find_strategy_artifacts(conn, ["A"])["A"]
        assert item["result_id"] == "approved-A"
        assert item["equity_path"] == str(results / "approved-A_equity.json")
    bundle = pf._build_cohort_bundle(["A"], force_refresh=True)
    assert len(bundle["returns"]["A"]) == 60
    assert bundle["sharpes"]["A"] == 0.0
    assert shared_pool.load_strategy_quality_scores(["A"]) == {"A": 0.0}


@pytest.mark.parametrize("edit", [
    "UPDATE strategies SET params='{\"rsi_period\":777}'",
    "UPDATE strategies SET symbol='BTC/USDT'",
    "UPDATE strategies SET timeframe='4h'",
    "UPDATE backtest_results SET deleted_at='2026-01-01'",
    "UPDATE backtest_results SET config_json=json_set(config_json,'$.what_if',1)",
    "UPDATE backtest_results SET config_json=json_set(config_json,'$.offline_example',1)",
    "UPDATE backtest_results SET config_json=json_set(config_json,'$.data_fingerprint','wrong')",
    "UPDATE backtest_results SET config_json=json_remove(config_json,'$.data_fingerprint')",
    "UPDATE backtest_results SET config_json=json_set(config_json,'$.execution_contract.fee_bps',0)",
    "UPDATE backtest_results SET config_json=json_set(config_json,'$.engine_version',-1)",
    "UPDATE backtest_results SET result_type='optimization'",
    "UPDATE backtest_results SET metrics_json=json_set(metrics_json,'$.status','running')",
    "UPDATE backtest_results SET end_date='2023-01-01'",
    "DELETE FROM strategy_events",
])
def test_same_ids_revalidate_before_reusing_cached_history(results: Path, edit: str) -> None:
    _admit("A", sharpe=2.0)
    assert pf._build_cohort_bundle(["A"], force_refresh=True)["returns"]
    assert shared_pool.load_strategy_quality_scores(["A"], force_refresh=True)["A"] == 2.0
    with get_db() as conn:
        conn.execute(edit)
    assert not pf._build_cohort_bundle(["A"])["returns"]
    assert shared_pool.load_strategy_quality_scores(["A"]) == {"A": 0.0}


def test_empty_cache_import_then_file_replacement_deletion_and_chart_only(results: Path) -> None:
    assert not pf._build_cohort_bundle(["A"], force_refresh=True)["returns"]
    _admit("A")
    first = pf._build_cohort_bundle(["A"])["returns"]["A"]
    assert len(first) == 60
    path = results / "approved-A_equity.json"
    original = path.read_bytes()
    path.write_text(json.dumps(_ledger(60, sign=-1)))
    assert not pf._build_cohort_bundle(["A"])["returns"]
    assert not pf._build_cohort_bundle(["A"], force_refresh=True)["returns"]
    path.write_bytes(original)
    assert pf._build_cohort_bundle(["A"])["returns"]["A"] == first
    path.unlink()
    assert not pf._build_cohort_bundle(["A"])["returns"]


def test_artifacts_from_different_aliases_are_never_spliced(results: Path) -> None:
    _admit("A")
    (results / "approved-A_trades.json").rename(results / "job-A_trades.json")
    bundle = pf._build_cohort_bundle(["A"], force_refresh=True)
    assert "A" not in bundle["returns"]
    assert bundle["reasons"]["A"] == "missing_trades"
    assert "A" not in bundle["intervals"]


def test_only_adjacent_verified_intervals_count(tmp_path: Path) -> None:
    path = tmp_path / "raw_equity.json"
    points = _ledger(90)
    for bad in ([points[0], points[-1]], points[::-1], points[:2] + points[1:]):
        path.write_text(json.dumps(bad))
        assert pf._load_daily_returns_from_equity(str(path)) == {}
    path.write_text(json.dumps(points[:2] + points[-2:]))
    assert len(pf._load_daily_returns_from_equity(str(path))) == 2


@pytest.mark.parametrize("days", [59, 60, 61])
def test_common_coverage_and_zero_sharpe(results: Path, days: int) -> None:
    metrics = _admit("A", days, sharpe=0.0)
    _admit("B", 61, sign=-1, sharpe=1.0)
    result = pf.evaluate_portfolio_fit("A", metrics)
    assert result["candidate_sharpe"] == 0.0
    assert result["peer_count"] == 1
    assert result["matched_peer_count"] == int(days >= 60)
    if days >= 60:
        assert result["status"] == "measured" and result["max_peer_corr"] == pytest.approx(-1, abs=.001)
    else:
        assert result["status"] == "unavailable" and result["max_peer_corr"] is None


def test_partial_cohort_and_flat_history_do_not_establish_diversification(results: Path) -> None:
    a = _admit("A")
    _admit("B", sign=-1)
    _admit("C", sign=0)
    result = pf.evaluate_portfolio_fit("A", a)
    assert result["status"] == "unavailable" and result["verdict"] is None
    assert result["peer_count"] == 2 and result["matched_peer_count"] == 1
    assert pf.open_book_correlation_multiplier("A", ["B", "C"])["multiplier"] == 1.0
    (results / "approved-C_equity.json").unlink()
    assert pf._build_cohort_bundle(["B", "C"])["portfolio_daily"] == {}


def test_empty_book_and_unreadable_cohort_are_different(results: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from forven import db

    assert pf.evaluate_portfolio_fit("A")["status"] == "not_applicable"

    def offline() -> None:
        raise OSError("offline")

    monkeypatch.setattr(db, "get_db", offline)
    assert pf.evaluate_portfolio_fit("A")["status"] == "error"


def test_missing_trade_directions_and_correlation_do_not_look_balanced(forven_db: Path) -> None:
    with get_db() as conn:
        for sid in ("A", "B"):
            conn.execute("""INSERT INTO strategies(id,name,symbol,status,stage)
                VALUES(?,?,'ETH/USDT','live_graduated','live_graduated')""", (sid, sid))
    brief = pf.live_portfolio_coverage_brief()
    assert brief["direction_priority"] is None
    assert brief["long_trade_share"] is brief["effective_bets"] is brief["mean_pairwise_corr"] is None
    assert "Priority gap" not in brief["summary_text"]


def test_side_units_and_missing_profit_factor() -> None:
    sides = {"long": {"total_trades": 21, "total_return_pct": -.05, "profit_factor": .7},
             "short": {"total_trades": 30, "total_return_pct": .1, "profit_factor": 1.5}}
    assert "-5.00%" in pf.evaluate_side_expectancy({"by_side": sides})["detail"]
    sides["long"].pop("profit_factor")
    missing = pf.evaluate_side_expectancy({"by_side": sides})
    assert missing["status"] == "unavailable" and missing["verdict"] is None
    assert pf.evaluate_side_expectancy({"by_side": {}})["status"] == "unavailable"


def _comparison_workflow() -> None:
    _admit("A")
    _admit("B", sign=-1)
    with get_db() as conn:
        conn.execute("DELETE FROM strategy_events WHERE strategy_id='A'")
        conn.execute("UPDATE strategies SET stage='gauntlet',status='gauntlet' WHERE id='A'")
        conn.execute("""INSERT INTO gauntlet_workflows(id,strategy_id,definition_version,status,created_at,updated_at)
                        VALUES ('wf','A',1,'running','2024-01-01','2024-01-01')""")
        conn.execute("""INSERT INTO gauntlet_steps(id,workflow_id,step_key,order_index,status,result_id,output_json,updated_at)
                        VALUES ('step','wf','confirmation_backtest',1,'passed','approved-A',
                                '{"result_id":"approved-A"}','2024-01-01')""")


@pytest.mark.parametrize("edit", ["metrics", "deleted", "membership", "curve", "new_result", "missing"])
def test_comparison_receipt_rechecked_before_commit(results: Path, edit: str) -> None:
    from forven import policy

    _comparison_workflow()
    with get_db() as conn:
        conn.execute("UPDATE backtest_results SET metrics_json=json_set(metrics_json,'$.avg_trade_pct',.003)")
    checks = policy.paper_evidence_status("A", policy.load_pipeline_config())
    assert checks.blocker is None, checks
    with get_db() as conn:
        assert pf.paper_comparison_current(conn, "A", checks.receipt)
        if edit == "metrics":
            conn.execute("UPDATE backtest_results SET metrics_json=json_set(metrics_json,'$.sharpe',1) WHERE strategy_id='B'")
        elif edit == "deleted":
            conn.execute("UPDATE backtest_results SET deleted_at=datetime('now') WHERE strategy_id='B'")
        elif edit == "membership":
            conn.execute("UPDATE strategies SET stage='archived',status='archived' WHERE id='B'")
        elif edit == "new_result":
            conn.execute("UPDATE gauntlet_steps SET result_id='changed' WHERE workflow_id='wf'")
        elif edit == "curve":
            (results / "approved-B_equity.json").write_text(json.dumps(_ledger(60)))
        else:
            (results / "approved-A_equity.json").unlink()
        assert not pf.paper_comparison_current(conn, "A", checks.receipt)


def test_workflow_identity_supersession_and_direction_binding(results: Path) -> None:
    import hashlib

    from forven.transition_evidence import workflow_confirmation

    _comparison_workflow()
    with get_db() as conn:
        row = workflow_confirmation(conn, "A")
        revision = hashlib.sha256(json.dumps(dict(row), sort_keys=True).encode()).hexdigest()
    fit = pf.evaluate_portfolio_fit("A", {"trade_mode": "both", "sharpe": 99.0}, expected_result_id="approved-A")
    assert fit["status"] == "measured"
    assert fit["result_revision"] == revision and set(fit["peer_result_revisions"]) == {"B"}
    assert fit["candidate_sharpe"] == 0.0 and fit["side_expectancy"]["status"] == "not_applicable"
    wrong = pf.evaluate_portfolio_fit("A", expected_result_id="different")
    assert wrong["status"] == wrong["side_expectancy"]["status"] == "unavailable"
    assert wrong["verdict"] is None and wrong["result_id"] is None
    with get_db() as conn:
        conn.execute("""INSERT INTO gauntlet_workflows(id,strategy_id,definition_version,status,created_at,updated_at)
                        VALUES ('later','A',2,'running','2024-01-02','2024-01-02')""")
    newer = pf.evaluate_portfolio_fit("A", expected_result_id="approved-A")
    assert newer["status"] == newer["side_expectancy"]["status"] == "unavailable"
    assert newer["result_revision"] is None


def test_projection_is_scoped_to_profile_and_detects_restoration(results: Path, tmp_path: Path) -> None:
    from forven import db
    from tests.conftest import _isolated_profile

    _admit("A")
    original = pf._build_cohort_bundle(["A"])["returns"]["A"]
    other = tmp_path / "other"
    other.mkdir()
    with _isolated_profile(other):
        db.init_runtime_db()
        _admit("A", sign=-1)
        assert pf._build_cohort_bundle(["A"])["returns"]["A"] != original
    assert pf._build_cohort_bundle(["A"])["returns"]["A"] == original


def test_intraday_gaps_and_observed_flat_days(tmp_path: Path) -> None:
    from forven.gauntlet.portfolio_series import Window, daily_returns

    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    rows = [{"timestamp": str(start + timedelta(hours=i)), "initial_equity": 100, "equity": 100}
            for i in range(24 * 5)]
    end = start + timedelta(hours=24 * 5 - 1)
    window = Window("profile", "rev", start.timestamp(), end.timestamp(), 3600, 100, 1)
    path = tmp_path / "raw_equity.json"
    path.write_text(json.dumps(rows))
    assert list(daily_returns(str(path), window).values()) == [0, 0, 0, 0]
    rows.pop(26)
    rows[-1]["equity"] = 101
    path.write_text(json.dumps(rows))
    assert list(daily_returns(str(path), window).values()) == [0, 0, .01]


@pytest.mark.parametrize("malformed", ["nan", "wrong_start", "wrong_capital", "infinite", "duplicate"])
def test_unusable_series_cannot_authorize_uplift(results: Path, malformed: str) -> None:
    _admit("A")
    _admit("B", sign=-1)
    path = results / "approved-A_equity.json"
    assert pf.open_book_correlation_multiplier("A", ["B"])["multiplier"] == 1.25
    rows = _ledger(60)
    if malformed == "wrong_start":
        rows.pop(0)
    elif malformed == "duplicate":
        rows.insert(21, rows[20])
    elif malformed == "wrong_capital":
        rows[20]["initial_equity"] = 2000
    else:
        rows[20]["equity"] = float("nan" if malformed == "nan" else "inf")
    path.write_text(json.dumps(rows))
    assert pf.open_book_correlation_multiplier("A", ["B"])["multiplier"] == 1
    assert pf.evaluate_portfolio_fit("A")["status"] == "unavailable"


def test_discovery_uses_observed_account_directions_only(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("Discovery must not query confirmation returns")

    monkeypatch.setattr(pf, "_build_cohort_bundle", forbidden)
    with get_db() as conn:
        for sid in ("A", "B"):
            conn.execute("""INSERT INTO strategies(id,name,symbol,status,stage,metrics)
                 VALUES(?,?,'ETH/USDT','live_graduated','live_graduated','{"by_side":{"long":{"trades":500}}}')""",
                         (sid, sid))
        for tid, scope, sd in (("1", "live", "{}"), ("2", "live", '{"paper_test_simulation":true}'),
                               ("3", "paper", "{}")):
            conn.execute("""INSERT INTO trades(id,strategy,strategy_id,asset,direction,status,execution_type,
                            opened_at,closed_at,signal_data) VALUES (?,'A','A','ETH','short','CLOSED',?,
                            '2024-01-01','2024-01-02',?)""", (tid, scope, sd))
    assert pf.live_portfolio_coverage_brief()["direction_status"] == "partial"
    with get_db() as conn:
        conn.execute("""INSERT INTO trades(id,strategy,strategy_id,asset,direction,status,execution_type,
                        opened_at,closed_at) VALUES ('4','B','B','ETH','long','CLOSED','live',
                        '2024-01-01','2024-01-02')""")
    brief = pf.live_portfolio_coverage_brief()
    assert brief["direction_status"] == "measured" and brief["direction_priority"] == "balanced"
    assert brief["long_trade_share"] == .5 and brief["mean_pairwise_corr"] is None


@pytest.mark.parametrize("bad", [None, float("nan"), float("inf"), True])
def test_unknown_scores_never_use_profit_factor(results: Path, bad: object) -> None:
    _admit("A")
    with get_db() as conn:
        raw = json.loads(conn.execute("SELECT metrics_json FROM backtest_results").fetchone()[0])
        raw.update(sharpe=bad, profit_factor=5000)
        conn.execute("UPDATE backtest_results SET metrics_json=?", (json.dumps(raw),))
    assert shared_pool.load_strategy_quality_scores(["A"]) == {"A": 0.0}
    assert pf.evaluate_portfolio_fit("A")["candidate_sharpe"] is None
