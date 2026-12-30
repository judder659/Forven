"""Private paper replays must reproduce a pin without writing to the source profile."""

from __future__ import annotations

import json
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from forven import backtest_api, config, data, db, paper_replay, paper_revalidation as queue, policy
from forven.dataeng import revisions
from tests.test_promotion_execution_contract import _contract
from tests.test_portfolio_fit_evidence import _comparison_workflow, _ledger, results as results


@pytest.mark.parametrize("settings", [
    {}, {"research_settings": {}}, {"research_settings": None}, {"research_settings": []},
    {"research_settings": {"research_holdout": None}}, {"research_settings": {"research_holdout": []}},
    {"research_settings": {"research_holdout": {"enabled": True, "roll": "manual", "cutoff": ""}}},
    {"research_settings": {"research_holdout": {"enabled": False, "roll": "manual", "cutoff": ""}}},
    {"research_settings": {"research_holdout": {"enabled": True, "roll": "manual", "cutoff": "2024-01-01"}}},
])
def test_private_replay_checks_the_same_research_boundary_before_any_work(
    results: Path, settings: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import research_contract, research_holdout
    from forven.source_reconciliation import divergence_key
    from tests.test_paper_revalidation import _claim, _reply

    monkeypatch.setattr(research_holdout, "unsealed", lambda: pytest.fail("No trial may run"))
    with db.get_db() as conn:
        claim, previous = _claim(conn)
    db.kv_set("forven:settings", settings)
    with db.get_db() as conn:
        inputs, hold = queue._inputs(conn, claim, divergence_key)
        try:
            expected = research_contract.research_read_cutoff()
        except research_holdout.HoldoutConfigurationError:
            assert not inputs and hold == "holdout_configuration"
            assert queue.finish(
                conn, claim, previous, _reply(previous), divergence_key, policy.valid_paper_replay_tests,
            ) == "holdout_configuration"
            assert conn.execute("SELECT count(*) FROM strategy_events").fetchone()[0] == 1
        else:
            assert hold is None
            projected = inputs["policy"]["forven:settings"]
            assert research_holdout.protected_cutoff(research_contract.research_holdout_settings(projected)) == expected
        assert not conn.execute("SELECT 1 FROM backtest_results WHERE result_type='holdout'").fetchone()


@pytest.mark.parametrize("raw", ["", "null", "[]", "{"])
def test_damaged_settings_blob_cannot_fall_back_to_private_replay_defaults(results: Path, raw: str) -> None:
    from forven.source_reconciliation import divergence_key
    from tests.test_paper_revalidation import _claim

    with db.get_db() as conn:
        claim, _ = _claim(conn)
        conn.execute("INSERT OR REPLACE INTO kv(key, value) VALUES ('forven:settings', ?)", (raw,))
        assert queue._inputs(conn, claim, divergence_key) == ({}, "holdout_configuration")
        assert queue._retry_settings(conn) is None


def _private_read(inputs: dict, source: Path, results: Path) -> dict:
    """Run in the real scratch worker, with its launch, filesystem and network guards."""
    from forven.strategies.backtest import load_backtest_candles

    try:
        (data.DATA_DIR / "outside-scratch").write_text("forbidden")
    except PermissionError:
        pass
    else:
        raise AssertionError("Replay could write outside its scratch directory")
    assert len(data.load_parquet("BTC/USDT", "1h")) == 501
    try:
        bars = load_backtest_candles("BTC", bars=500, timeframe="1h", as_of=inputs["pin"], enrich_market_data=False)
    except data.AsOfReconstructionError as exc:
        return {"error": str(exc)}
    return {"count": len(bars), "first": float(bars.close.iloc[0]), "last": bars.index[-1].isoformat()}


def test_private_replay_has_read_only_access_to_the_exact_pinned_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(data, "DATA_DIR", tmp_path / "source" / "ohlcv")
    ticks = pd.date_range("2024-01-01", periods=501, freq="h", tz="UTC")
    bars = pd.DataFrame(dict(timestamp=ticks, open=10., high=12., low=9., close=11., volume=1.))
    data.save_parquet(bars.iloc[:500].drop(index=100), "BTC/USDT", "1h")
    bars.loc[0, "close"] = 10.
    data.save_parquet(bars.iloc[:500], "BTC/USDT", "1h")
    assert data.append_bars("BTC/USDT", "1h", bars.iloc[500:]) == 1
    pin = (ticks[450] + pd.Timedelta(minutes=30)).isoformat()
    start = subprocess.Popen

    def probe(command: list[str], **kwargs: Any) -> subprocess.Popen:
        assert command[1:] == ["-m", "forven.paper_replay"]
        # Only replace the numerical workload. main installs the actual audit hook.
        code = (
            "from tests.test_private_replay_provenance import _private_read\n"
            "from forven import paper_replay\n"
            "paper_replay.replay = _private_read\n"
            "paper_replay.main()"
        )
        return start([command[0], "-c", code], **{**kwargs, "stderr": None})

    monkeypatch.setattr(subprocess, "Popen", probe)

    def read() -> dict:
        return queue._run_isolated({"pin": pin}, str(tmp_path / "unused"), data.DATA_DIR)

    def history() -> dict[Path, tuple[bytes, int]]:
        return {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in data.DATA_DIR.parent.rglob("*") if p.is_file()}

    before = history()
    assert read() == {"count": 449, "first": 11., "last": ticks[449].isoformat()}
    assert history() == before
    revisions.revision_path("BTC/USDT", "1h").write_bytes(b"damaged revision log")
    before = history()
    assert "revision log" in read()["error"]
    assert history() == before


def test_replay_refuses_publication_in_progress_or_changed_during_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(data, "DATA_DIR", tmp_path / "ohlcv")
    bars = pd.DataFrame([dict(timestamp=pd.Timestamp("2024-01-01", tz="UTC"), open=10., high=12.,
                              low=9., close=11., volume=1.)])
    data.save_parquet(bars, "BTC/USDT", "1h")
    monkeypatch.setenv("FORVEN_REPLAY_READ_ONLY", "1")
    with revisions.revision_write_lock("BTC/USDT", "1h"), pytest.raises(data.AsOfReconstructionError):
        data.load_parquet("BTC/USDT", "1h", as_of="2024-01-02")
    # A legacy import or a Windows release can leave no marker at all.
    lock = Path(revisions.revision_write_lock("BTC/USDT", "1h").lock_file)
    lock.unlink(missing_ok=True)
    assert len(data.load_parquet("BTC/USDT", "1h", as_of="2024-01-02")) == 1
    assert not lock.exists()
    load = data.read_lake_frame

    def change(*args: Any, **kwargs: Any) -> pd.DataFrame:
        frame = load(*args, **kwargs)
        lock.touch()
        return frame

    monkeypatch.setattr(data, "read_lake_frame", change)
    with pytest.raises(data.AsOfReconstructionError, match="changed during"):
        data.load_parquet("BTC/USDT", "1h", as_of="2024-01-02")


@pytest.mark.parametrize("damage", [None, "equity", "trades", "trades_is", "unstamped"])
def test_private_confirmation_cache_binds_all_ledgers_through_commit(
    results: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str | None,
) -> None:
    _comparison_workflow()
    points = _ledger(60)
    first, last = points[0]["timestamp"], points[-1]["timestamp"]
    pin = "2024-03-04T00:00:00Z"
    contract = _contract(timeframe="1d")
    measure = dict(start_date=first, end_date=last, total_trades=1, avg_trade_pct=.003, sharpe=1.2)
    backtest_api._persist_backtest_result_row(
        result_id="approved-A", strategy_id="A", result_type="backtest", symbol="ETH/USDT", timeframe="1d",
        start_date=first, end_date=last,
        metrics={**measure, "out_of_sample": measure, "in_sample": {"total_trades": 0}, "scored_window": "whole"},
        config={"whole_window": True, "as_of": pin, "execution_contract": contract},
    )
    backtest_api._write_backtest_result_artifacts(
        "approved-A", "", [dict(entry_time=first, exit_time=last, direction="long", pnl_pct=.003)],
        equity_curve=points, in_sample_trades=[],
    )
    with db.get_db() as conn:
        conn.execute("UPDATE strategies SET stage='archived',status='archived' WHERE id!='A'")
    cfg = policy.load_pipeline_config()
    assert policy.paper_evidence_status("A", cfg).blocker is None
    if damage == "unstamped":
        with db.get_db() as conn:
            conn.execute("UPDATE backtest_results SET config_json=json_remove(config_json,'$.scored_artifacts')")
    elif damage:
        file = results / f"approved-A_{damage}.json"
        file.write_bytes(file.read_bytes() + b" ")
    scratch_results = tmp_path / "scratch-results"
    inputs = dict(start=first, end=last, oos_start=first, oos_end=last, as_of=pin, admitted_at=pin,
                  contract=contract, whole_window=True)
    optimizer = {"selection_window": {"start": "2023-01-01"}, "validation_window": {"start": first, "end": last}}
    stamps: dict[str, str] = {}
    with monkeypatch.context() as patch, db.get_db() as conn, closing(sqlite3.connect(":memory:")) as scratch:
        patch.setattr(config, "repo_results_dir", lambda: scratch_results)
        scratch.execute(conn.execute("SELECT sql FROM sqlite_master WHERE name='backtest_results'").fetchone()[0])
        row = dict(conn.execute("SELECT * FROM strategies WHERE id='A'").fetchone())
        paper_replay._reuse(conn, scratch, inputs, row, results, optimizer, cfg, stamps)
        if damage:
            assert not stamps and not list(scratch_results.glob("*"))
            assert not scratch.execute("SELECT 1 FROM backtest_results").fetchone()
            return
        assert set(stamps) == {"approved-A"}
        assert policy.paper_evidence_status("A", cfg).blocker is None
        stored = scratch.execute("SELECT config_json FROM backtest_results").fetchone()
        manifest = json.loads(stored[0])["scored_artifacts"]
        for suffix in ("equity", "trades", "trades_is"):
            name = f"approved-A_{suffix}.json"
            assert (results / name).read_bytes() == (scratch_results / name).read_bytes()
    with db.get_db() as conn:
        proof = {"reused": stamps, "result_id": "approved-A"}
        accepted: dict = {}
        assert queue._reused_current(conn, "A", proof, accepted=accepted)
        assert accepted == {"scored_binding": manifest["binding"]}
        (results / "approved-A_equity.json").write_bytes(b"[]")
        assert not queue._reused_current(conn, "A", proof)


@pytest.mark.parametrize("replace", [True, False])
def test_paper_only_receipt_requires_the_cached_files_at_commit(results: Path, replace: bool) -> None:
    from forven.source_reconciliation import divergence_key
    from forven.strategies.execution_contract import accepted_execution
    from tests.test_paper_revalidation import _claim, _reply

    with db.get_db() as conn:
        claim, inputs = _claim(conn)
    proof = _reply(inputs)
    proof["result_id"] = "cached"
    start, end = inputs["start"], inputs["end"]
    backtest_api._persist_backtest_result_row(
        result_id="cached", strategy_id="S01", symbol="ETH/USDT", timeframe="1h", result_type="backtest",
        start_date=start, end_date=end, metrics={"total_trades": 1, "out_of_sample": {"total_trades": 1}},
        config={"execution_contract": proof["contract"]},
    )
    backtest_api._write_backtest_result_artifacts(
        "cached", "", [dict(entry_time=start, exit_time=end, direction="long", pnl_pct=.003)],
        equity_curve=[dict(timestamp=start, equity=10000.), dict(timestamp=end, equity=10030.)], in_sample_trades=[],
    )
    with db.get_db() as conn:
        row = conn.execute("SELECT * FROM backtest_results WHERE result_id='cached'").fetchone()
        proof["reused"] = {"cached": queue._result_stamp(row)}
        if replace:
            (results / "cached_equity.json").write_bytes(b"[]")
        status = queue.finish(conn, claim, inputs, proof, divergence_key, policy.valid_paper_replay_tests)
        accepted = accepted_execution(conn, "S01", include_paper_recheck=True)
        if replace:
            assert status == "policy_changed" and accepted["result_id"] == inputs["result_id"]
        else:
            assert status == "passed" and accepted["scope"] == "paper_only"
            assert accepted["scored_binding"] == json.loads(row["config_json"])["scored_artifacts"]["binding"]
        assert conn.execute("SELECT stage FROM strategies WHERE id='S01'").fetchone()[0] == "paper"
