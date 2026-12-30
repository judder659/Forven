"""The producer of a result owns its scored ledgers, even across new reviews."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from pathlib import Path
from typing import NoReturn

import numpy as np
import pandas as pd
import pytest

from forven import backtest_api, policy
from forven.db import get_db
from forven.gauntlet import portfolio_fit as fit
from forven.strategies.execution_contract import capture_confirmation
from tests.test_portfolio_fit_evidence import _admit, _comparison_workflow, _ledger, results as results

pytestmark = [pytest.mark.gate_plan_defaults, pytest.mark.dsr_gate_default]


def _config(sid: str) -> dict:
    with get_db() as conn:
        row = conn.execute("SELECT config_json FROM backtest_results WHERE result_id=?", (f"approved-{sid}",)).fetchone()
    return json.loads(row[0])


def _replace_result(sid: str, *, config: dict, sign: int = -1, job_id: str = "") -> None:
    """Publish a new complete run through the normal two writers, reusing its old ID."""
    with get_db() as conn:
        row = dict(conn.execute("SELECT * FROM backtest_results WHERE result_id=?", (f"approved-{sid}",)).fetchone())
    backtest_api._persist_backtest_result_row(
        result_id=row["result_id"], strategy_id=sid, symbol=row["symbol"], timeframe=row["timeframe"],
        result_type="backtest", start_date=row["start_date"], end_date=row["end_date"],
        metrics=json.loads(row["metrics_json"]), config=config, created_at=row["created_at"],
    )
    backtest_api._write_backtest_result_artifacts(
        row["result_id"], job_id, [{"entry_time": row["start_date"], "exit_time": row["end_date"],
                                    "direction": "long", "pnl_pct": 0.0}],
        equity_curve=_ledger(60, sign=sign), in_sample_trades=[],
    )


def _paper_peers() -> dict:
    _comparison_workflow()
    _admit("C", asset="SOL")
    with get_db() as conn:
        conn.execute("UPDATE backtest_results SET metrics_json=json_set(metrics_json,'$.avg_trade_pct',.003)")
    return policy.load_pipeline_config()


@pytest.mark.parametrize("owner", ["A", "C"])
def test_substituted_curve_holds_new_and_old_reviews(results: Path, owner: str) -> None:
    cfg = _paper_peers()
    assert cfg["paper_door"]["mode"] == "research"
    before = policy.paper_evidence_status("A", cfg)
    assert before.blocker and before.blocker[1] == "redundant_correlated_twin"
    assert before.portfolio["max_peer_corr"] == 1.0
    path = results / f"approved-{owner}_equity.json"
    original = path.read_bytes()
    saved = path.stat()
    shutil.copyfile(results / "approved-B_equity.json", path)
    os.utime(path, ns=(saved.st_atime_ns, saved.st_mtime_ns))
    after = policy.paper_evidence_status("A", cfg)
    assert after.receipt["checks"]["portfolio_correlation"]["enforced"]
    assert before.receipt["peer_result_ids"] == after.receipt["peer_result_ids"]
    assert after.blocker and after.portfolio["verdict"] is None
    assert after.portfolio["exclusions"][owner] == "artifact_content_mismatch"
    assert owner not in after.receipt["projection_revisions"]
    with get_db() as conn:
        assert not fit.paper_comparison_current(conn, "A", before.receipt)
        assert not fit.paper_comparison_current(conn, "A", after.receipt)
    path.write_bytes(original)
    restored = policy.paper_evidence_status("A", cfg)
    assert restored.blocker and restored.blocker[1] == "redundant_correlated_twin"
    with get_db() as conn:
        assert not fit.paper_comparison_current(conn, "A", before.receipt)
        assert fit.paper_comparison_current(conn, "A", restored.receipt)


@pytest.mark.parametrize("suffix", ["trades", "trades_is"])
def test_same_count_trade_replacement_invalidates_comparison_and_sizing(results: Path, suffix: str) -> None:
    _comparison_workflow()
    _replace_result("B", config=_config("B"))
    cfg = policy.load_pipeline_config()
    with get_db() as conn:
        conn.execute("UPDATE backtest_results SET metrics_json=json_set(metrics_json,'$.avg_trade_pct',.003)")
    before = policy.paper_evidence_status("A", cfg)
    assert before.blocker is None and before.portfolio["verdict"] == "PASS"
    assert fit.open_book_correlation_multiplier("A", ["B"])["multiplier"] == 1.25
    path = results / f"approved-B_{suffix}.json"
    rows = json.loads(path.read_bytes())
    if rows:
        rows[0]["direction"] = "short"
    path.write_text(json.dumps(rows) + "\n")
    after = policy.paper_evidence_status("A", cfg)
    assert after.blocker and after.portfolio["trade_overlap_status"] == "unavailable"
    assert fit.open_book_correlation_multiplier("A", ["B"])["multiplier"] == 1.0
    with get_db() as conn:
        assert not fit.paper_comparison_current(conn, "A", before.receipt)
        assert not fit.paper_comparison_current(conn, "A", after.receipt)


@pytest.mark.parametrize("change", ["unstamped", "copied", "dataset", "window", "metrics", "input"])
def test_fresh_projection_cannot_authenticate_legacy_or_changed_owner(results: Path, change: str) -> None:
    _admit("A")
    _admit("B", sign=-1, sharpe=1.1)
    assert fit.open_book_correlation_multiplier("A", ["B"])["multiplier"] == 1.25
    cfg = _config("B")
    if change == "unstamped":
        del cfg["scored_artifacts"]
    elif change == "copied":
        cfg["scored_artifacts"] = _config("A")["scored_artifacts"]
        shutil.copyfile(results / "approved-A_equity.json", results / "approved-B_equity.json")
    elif change == "dataset":
        cfg["data_identity"] = {"symbol": "ETH/USDT", "timeframe": "1d", "checksum": "different"}
    elif change == "window":
        cfg["start"] = "2023-01-01"
    elif change == "input":
        cfg["scored_input_sha256"] = "a" * 64
    with get_db() as conn:
        conn.execute("UPDATE backtest_results SET config_json=? WHERE strategy_id='B'", (json.dumps(cfg),))
        if change == "metrics":
            conn.execute("UPDATE backtest_results SET metrics_json=json_set(metrics_json,'$.sharpe',90) WHERE strategy_id='B'")
    assert fit.open_book_correlation_multiplier("A", ["B"])["multiplier"] == 1.0
    assert "B" not in fit._build_cohort_bundle(["B"], force_refresh=True)["returns"]
    with get_db() as conn:
        assert not fit.verified_quality_scores(conn, ["B"])
    # Reading or rewriting files alone must never backfill a trusted manifest.
    backtest_api._write_backtest_result_artifacts("approved-B", "", [], equity_curve=_ledger(60, sign=-1))
    assert _config("B") == cfg
    assert not fit._build_cohort_bundle(["B"])["returns"]


def test_same_id_rerun_needs_new_admission_even_with_the_same_execution_contract(results: Path) -> None:
    _comparison_workflow()
    with get_db() as conn:
        row = dict(conn.execute("SELECT * FROM strategies WHERE id='A'").fetchone())
        admission = capture_confirmation(conn, row)
        assert admission["verified"] and admission["scored_binding"]
        conn.execute("""INSERT INTO strategy_events(strategy_id, from_state, to_state, actor, details_json)
                        VALUES ('A','gauntlet','paper','system',?)""", (json.dumps({"execution_validation": admission}),))
        conn.execute("UPDATE strategies SET stage='paper',status='paper' WHERE id='A'")
    original = fit._build_cohort_bundle(["A"])["returns"]["A"]
    _replace_result("A", config=_config("A"))
    assert not fit._build_cohort_bundle(["A"])["returns"]
    with get_db() as conn:
        updated = capture_confirmation(conn, row)
        assert updated["scored_binding"] != admission["scored_binding"]
        conn.execute("UPDATE strategy_events SET details_json=? WHERE strategy_id='A'",
                     (json.dumps({"execution_validation": updated}),))
    assert fit._build_cohort_bundle(["A"])["returns"]["A"] != original


def test_live_baseline_replacement_uses_the_newly_accepted_history(results: Path) -> None:
    from forven.strategies.live_revalidation import accept_live_execution_baseline

    _admit("A")
    with get_db() as conn:
        conn.execute("UPDATE strategies SET stage='live_graduated',status='live_graduated' WHERE id='A'")
        conn.execute("""INSERT INTO strategy_events(strategy_id,from_state,to_state,actor)
                        VALUES ('A','paper','live_graduated','user')""")
    before = accept_live_execution_baseline("A", "approved-A", actor="user", reason="Initial review")
    assert before["scored_binding"] == _config("A")["scored_artifacts"]["binding"]
    original = fit._build_cohort_bundle(["A"])["returns"]["A"]
    _replace_result("A", config=_config("A"))
    assert not fit._build_cohort_bundle(["A"])["returns"]
    after = accept_live_execution_baseline("A", "approved-A", actor="user", reason="Reviewed replacement")
    assert before["scored_binding"] != after["scored_binding"]
    assert fit._build_cohort_bundle(["A"])["returns"]["A"] != original


def test_empty_peer_set_cannot_hide_a_replaced_published_candidate(results: Path) -> None:
    cfg = _paper_peers()
    with get_db() as conn:
        conn.execute("UPDATE strategies SET stage='archived',status='archived' WHERE id!='A'")
    before = policy.paper_evidence_status("A", cfg)
    assert before.blocker is None and before.portfolio["reason"] == "empty_peer_set"
    with get_db() as conn:
        assert fit.paper_comparison_current(conn, "A", before.receipt)
    shutil.copyfile(results / "approved-B_equity.json", results / "approved-A_equity.json")
    after = policy.paper_evidence_status("A", cfg)
    assert after.blocker and after.portfolio["status"] == "unavailable"
    with get_db() as conn:
        assert not fit.paper_comparison_current(conn, "A", before.receipt)
        assert not fit.paper_comparison_current(conn, "A", after.receipt)


def test_a_previous_peer_cannot_change_during_the_final_file_check(
    results: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _paper_peers()
    before = policy.paper_evidence_status("A", cfg)
    read = fit._scored_sources

    def change_after_peer(item: fit.PortfolioEvidence) -> tuple[fit.FileRevision, ...]:
        sources = read(item)
        if item["result_id"] == "approved-A":
            shutil.copyfile(results / "approved-A_equity.json", results / "approved-B_equity.json")
        return sources

    monkeypatch.setattr(fit, "_scored_sources", change_after_peer)
    with get_db() as conn:
        assert not fit.paper_comparison_current(conn, "A", before.receipt)


def test_publication_must_match_the_scored_trade_counts(results: Path) -> None:
    _admit("A")
    with get_db() as conn:
        conn.execute("UPDATE backtest_results SET metrics_json=json_set(metrics_json,'$.total_trades',2)")
    _replace_result("A", config=_config("A"))
    assert "binding" not in _config("A")["scored_artifacts"]
    assert not fit._build_cohort_bundle(["A"])["returns"]


def test_background_job_progress_does_not_change_ledger_identity(results: Path) -> None:
    from forven.api_domains.backtest_jobs import _update_job

    _admit("A")
    config = {**_config("A"), "background_submit": True}
    with get_db() as conn:
        conn.execute("""UPDATE backtest_results SET config_json=?,metrics_json='{"status":"queued"}'
                        WHERE strategy_id='A'""", (json.dumps({**config, "status": "running"}),))
    points = _ledger(60)
    start, end = points[0]["timestamp"], points[-1]["timestamp"]
    backtest_api._persist_backtest_result_row(
        result_id="approved-A", strategy_id="A", symbol="ETH/USDT", timeframe="1d", result_type="backtest",
        start_date=start, end_date=end, metrics={"total_trades": 1, "start_date": start, "end_date": end},
        config={**config, "status": "running"},
    )
    assert _update_job("approved-A", expected_job="job-A", expected_status="running", progress="saving")
    backtest_api._write_backtest_result_artifacts(
        "approved-A", "job-A", [{"entry_time": start, "exit_time": end, "direction": "long", "pnl_pct": .001}],
        equity_curve=points,
    )
    assert not fit._build_cohort_bundle(["A"])["returns"]
    assert _update_job("approved-A", expected_job="job-A", expected_status="running", status="succeeded",
                       completed_at="2025-01-01", progress=None)
    assert len(fit._build_cohort_bundle(["A"])["returns"]["A"]) == 60


@pytest.mark.parametrize("fault", ["disk", "row_changed", "path_changed", "wrong_job"])
def test_only_original_writer_bytes_can_complete_publication(
    results: Path, monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    _admit("A")
    old_config = _config("A")
    write = backtest_api.write_artifact

    def interrupt(directory: Path, name: str, payload: str) -> None:
        if name.endswith("_equity.json"):
            # An earlier file with this name still exists. It must be unusable
            # while the replacement's row and ledgers are committed separately.
            assert not fit._build_cohort_bundle(["A"])["returns"]
            if fault == "disk":
                raise OSError("test write interrupted")
            if fault == "row_changed":
                with get_db() as conn:
                    conn.execute("UPDATE backtest_results SET config_json=json_set(config_json,'$.start','2023-01-01')")
            if fault == "path_changed":
                write(directory, name, json.dumps(_ledger(60)))
                return
        write(directory, name, payload)

    with monkeypatch.context() as patch:
        patch.setattr(backtest_api, "write_artifact", interrupt)
        _replace_result("A", config=old_config, job_id="unrelated" if fault == "wrong_job" else "")
    assert not fit._build_cohort_bundle(["A"])["returns"]
    current = _config("A")["scored_artifacts"]
    assert current != old_config["scored_artifacts"]
    if fault == "path_changed":
        expected = json.dumps(_ledger(60, sign=-1), separators=(",", ":")).encode()
        assert current["files"]["equity"] == hashlib.sha256(expected).hexdigest()
    else:
        assert "binding" not in current


def test_measured_reduction_survives_a_substituted_second_peer(results: Path) -> None:
    _admit("A")
    _admit("B")
    _admit("C", sign=-1)
    _admit("D")
    shutil.copyfile(results / "approved-D_equity.json", results / "approved-C_equity.json")
    with get_db() as conn:
        partial = fit.open_book_correlation_multiplier("A", ["B", "C"], read_conn=conn)
        measured = fit.open_book_correlation_multiplier("A", ["B"], read_conn=conn)
    assert partial["multiplier"] == measured["multiplier"] < 1
    assert partial["open_peers_matched"] == 1 and partial["open_peers_total"] == 2


def test_generated_rsi_histories_cannot_be_exchanged_at_default_paper_review(
    results: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import data, data_manager
    from forven.strategies import backtest

    def deny(*args: object, **kwargs: object) -> NoReturn:
        pytest.fail("Unexpected remote operation or strategy mutation")

    for target in ("socket.socket.connect", "socket.socket.sendto", "socket.socket.connect_ex",
                   "socket.create_connection", "socket.getaddrinfo"):
        monkeypatch.setattr(target, deny)
    monkeypatch.setattr(data, "DATA_DIR", tmp_path / "ohlcv")
    monkeypatch.setenv("FORVEN_DATA_DIR", str(tmp_path / "ohlcv"))
    monkeypatch.setattr(data, "submit_ingestion", deny)
    monkeypatch.setattr(backtest, "_run_remote_backtest", deny)
    monkeypatch.setattr(backtest, "_sync_strategy_metrics_and_promote_if_eligible", deny)
    monkeypatch.setattr(data_manager.data_manager, "enrich", lambda frame, *a, **kw: frame)
    monkeypatch.setattr(backtest, "_enrich_with_market_data", lambda frame, *a, **kw: frame.assign(funding_rate=0.0))
    cfg = _paper_peers()
    params = {"ema_fast": 3, "ema_slow": 6}
    times = pd.date_range(end="2024-12-31 23:00", periods=24 * 111, freq="1h", tz="UTC")
    fingerprints = {}
    for sid, asset, phase in (("A", "ETH", 0), ("B", "BTC", 17), ("C", "SOL", 0)):
        rid = f"approved-{sid}"
        symbol = f"{asset}/USDT"
        price = 100 + 4 * np.sin((np.arange(len(times)) + phase) / 6)
        series = pd.DataFrame(dict(timestamp=times, open=price, high=price+1, low=price-1, close=price+.1, volume=18.))
        data.save_parquet(series, symbol, "1h")
        with get_db() as conn:
            conn.execute("UPDATE strategies SET timeframe='1h', symbol=?, params=? WHERE id=?",
                         (symbol, json.dumps(params), sid))
        report = backtest.backtest_strategy(
            sid, asset, "rsi_momentum", params, bars=24 * 100, timeframe="1h",
            start_date=times[-24 * 100].isoformat(), end_date=times[-1].isoformat(), whole_window=True,
            regime_gate=False, sync_strategy_state=False, persist_legacy_run=False,
        )
        assert "error" not in report, report.get("error")
        metrics = report["metrics"]
        assert metrics["funding_complete"] and metrics["total_trades"] >= 20 and metrics["avg_trade_pct"] > .0013
        fingerprints[sid] = metrics["scored_input_sha256"]
        backtest_api._persist_backtest_result_row(
            result_id=rid, strategy_id=sid, result_type="backtest", symbol=symbol, timeframe="1h",
            metrics=metrics, config={"status": "succeeded", "whole_window": True},
            start_date=report["start_date"], end_date=report["end_date"],
        )
        backtest_api._write_backtest_result_artifacts(
            rid, "", report["trades"], equity_curve=report["equity_curve"], in_sample_trades=report["is_trades"],
        )
        assert _config(sid)["scored_input_sha256"] == fingerprints[sid]
        if sid != "A":
            acceptance = {"verified": True, "contract": metrics["execution_contract"], "result_id": rid,
                          "scored_binding": _config(sid)["scored_artifacts"]["binding"]}
            with get_db() as conn:
                conn.execute("UPDATE strategy_events SET details_json=? WHERE strategy_id=?",
                             (json.dumps({"execution_validation": acceptance}), sid))
    assert fingerprints["A"] == fingerprints["C"] != fingerprints["B"]
    before = policy.paper_evidence_status("A", cfg)
    assert before.blocker and before.blocker[1] == "redundant_correlated_twin", before.portfolio
    assert before.portfolio["max_peer_corr"] == 1.0
    shutil.copyfile(results / "approved-B_equity.json", results / "approved-C_equity.json")
    after = policy.paper_evidence_status("A", cfg)
    with get_db() as conn:
        assert not fit.paper_comparison_current(conn, "A", before.receipt)
        assert not fit.paper_comparison_current(conn, "A", after.receipt)
    assert after.blocker and after.portfolio["verdict"] is None
    assert after.portfolio["exclusions"]["C"] == "artifact_content_mismatch"
