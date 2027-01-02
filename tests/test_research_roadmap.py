from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

from forven import alpha_studies, experiment_lineage, funding_review, shadow_policy
from forven.db import get_db
from forven.portfolio.contribution import compare
from forven.portfolio.examples import rehearsal
from tests.test_live_attribution import _insert_trade


def test_panel_lags_coefficients_and_rejects_future() -> None:
    end = pd.Timestamp("2026-03-01", tz="UTC")
    idx = pd.date_range(end - pd.Timedelta(days=150), end, freq="4h", inclusive="left")
    rng = np.random.default_rng(204)
    frames = {}
    for name in ("BTC", "ETH", "ADA", "DOGE", "SOL", "XRP"):
        price = pd.Series(
            100 * np.exp(rng.normal(0.0002, 0.02, len(idx)).cumsum()), index=idx
        )
        frames[name + "/USDT"] = pd.DataFrame(
            dict(
                open=price,
                high=price * 1.01,
                low=price * 0.99,
                close=price,
                volume=100,
                funding_rate=0.00001,
                open_interest=rng.uniform(1, 5, len(idx)),
                basis=rng.normal(size=len(idx)),
                taker_buy_sell_ratio=rng.uniform(0.3, 2, len(idx)),
                iv_btc=price,
                iv_eth=price,
                sector="sample_sector",
            )
        )
    panel = alpha_studies.study(frames, end, 4.5, 2.0)
    assert any(
        r["name"] == "rotation" and r["sample"] == "repeat" and r["pairs"] > 0
        for r in panel["comparisons"]
    )
    assert "crowding" in panel["pending"]
    assert any(r["name"] == "sector_breadth" for r in panel["comparisons"])
    json.dumps(panel, allow_nan=False)
    a, b, c = [f.close for f in list(frames.values())[:3]]
    x = alpha_studies.residual(a, b, c)
    changed = b.copy()
    changed.iloc[-3:] *= 4
    pd.testing.assert_series_equal(x[:-3], alpha_studies.residual(a, changed, c)[:-3])
    with pytest.raises(ValueError, match="outside_selection"):
        alpha_studies.study(frames, end - pd.Timedelta(days=1), 4.5, 2.0)


def test_replay_recomputes_families_and_capacity() -> None:
    tape = rehearsal()
    report = compare(tape)
    assert report["baseline"]["fills"] == 8
    assert report["baseline"]["peak_stop_usd"]["all"] > 0
    assert report["comparisons"][-1]["comparison"] == "capacity_filter"
    assert any(row["counterfactual"]["fills"] < 8 for row in report["comparisons"][:-1])
    assert all("exploratory" in row["reasons"] for row in report["comparisons"])


def test_parent_and_behavior_are_distinct(forven_db: object) -> None:
    with get_db() as conn:
        idea = dict(
            id="A",
            mechanism="Funding spike",
            market_thesis="funding",
            target_assets=["ADA"],
            target_timeframes=["4h"],
        )
        a = experiment_lineage.declare(conn, idea)
        b = experiment_lineage.declare(conn, {**idea, "id": "B", "title": "Renamed"})
        c = experiment_lineage.declare(
            conn,
            {
                **idea,
                "id": "C",
                "mechanism": "changed",
                "derived_from_hypothesis_id": "A",
            },
        )
        assert a["lineage"] == b["lineage"] == c["lineage"]
    start = datetime(2025, 1, 1, tzinfo=timezone.utc)
    end = start + timedelta(days=1)
    row = dict(
        entry_time=start.isoformat(), exit_time=end.isoformat(), direction="long"
    )
    x = experiment_lineage.behavior([row], start, end)
    y = experiment_lineage.behavior([{**row, "direction": "short"}], start, end)
    assert experiment_lineage.overlap(x, y) == {"entries": 0, "hours": 0}
    assert experiment_lineage.overlap(x, x) == {"entries": 1, "hours": 1}
    assert experiment_lineage.behavior([row], start, end - timedelta(hours=1)) is None


def test_freeze_includes_rejected_and_unknown() -> None:
    entry = dict(eligible=True, slow=False, paper_days=30, confirmation={"matched": 10})
    assert shadow_policy.decisions(entry, None, {}) == dict(
        current=True, selection_adjusted=None, strict=None
    )
    metrics = dict(total_trades=30, profit_factor=1.1)
    assert all(shadow_policy.decisions(entry, 0.90, metrics).values())
    assert not shadow_policy.decisions(entry, 0.89, metrics)["selection_adjusted"]
    assert not any(
        shadow_policy.decisions({**entry, "eligible": False}, 0.99, metrics).values()
    )


def test_funding_retry_is_read_only(
    forven_db: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from forven import market_data
    from forven.strategies import backtest

    start = pd.Timestamp("2026-02-01", tz="UTC")
    monkeypatch.setattr(market_data, "resolve_market_data_source", lambda: "binance")
    monkeypatch.setattr(
        backtest,
        "_offline_example_series",
        lambda *args: ([(start.value // 1000000, 0.001)], [], pd.Timedelta(hours=8)),
    )
    with get_db() as conn:
        _insert_trade(
            conn,
            "review",
            "S1",
            execution_type="paper",
            opened_at=start.isoformat(),
            closed_at=(start + pd.Timedelta(hours=2)).isoformat(),
            extra_signal_data=dict(
                kernel_managed=True,
                funding_complete=False,
                kernel_equity_at_entry=1000.0,
                execution_assumptions={"include_funding": True},
                validation_result_id="B1",
                funding_evidence=dict(asset="BTC", venue="binance"),
            ),
        )
        count = conn.total_changes
        result = funding_review.proposal(conn, "review")
        assert result["status"] == "proposal"
        assert result["proposed_funding_usd"] == pytest.approx(2.0)
        assert conn.total_changes == count


def test_operator_report_is_read_only_and_preserves_unknowns(forven_db: object) -> None:
    from forven.api_domains.forward_evidence import report, retry
    from forven.routers.portfolio import router

    with get_db() as conn:
        _insert_trade(
            conn,
            "t1",
            "S1",
            execution_type="paper",
            close_reason="stop_loss",
            net_pnl_pct=2.0,
            opened_at=(datetime.now(timezone.utc) - timedelta(days=3)).isoformat(),
            closed_at=(datetime.now(timezone.utc) - timedelta(days=2)).isoformat(),
            extra_signal_data={"funding_complete": False},
        )
    audit = report()
    assert router.dependencies
    assert audit["stops"][0]["id"] == "t1"
    assert audit["funding"][0]["overdue"] == 1
    assert audit["research"]["per_hour"] is None
    assert retry("t1")["reason"] == "ineligible_evidence"
    json.dumps(audit, allow_nan=False)


def test_prospective_bars_ignore_revisions_and_unfinished_data(
    forven_db: object,
) -> None:
    from forven import paper_panel

    start = pd.Timestamp("2026-01-01", tz="UTC")
    now = start + pd.Timedelta(hours=5)
    data = pd.DataFrame(
        dict(open=100.0, close=101.0, high=102.0, low=99.0, volume=25.0), index=[start]
    )
    costs = dict(fee_bps=4.5, slippage_bps=2.0)
    assert paper_panel.snapshot(data, "BTC", start, "binance", costs) is None
    shot = paper_panel.snapshot(data, "BTC", now, "binance", costs)
    assert shot
    with get_db() as conn:
        paper_panel.record(conn, shot)
        paper_panel.record(conn, {**shot, "fields": {"close": 500}})
        assert not paper_panel.load(conn, start)
        assert paper_panel.load(conn, now) == [shot]
    rows = [
        {
            **shot,
            "asset": asset,
            "opened_ms": shot["opened_ms"] + i * 14400000,
            "received_ms": shot["received_ms"] + i * 14400000,
        }
        for i in range(170)
        for asset in ("BTC", "ETH", "ADA")
    ]
    report = paper_panel.evaluate(rows, now + timedelta(days=32))
    assert report["scope"] == "paper" and report["markets"] == 3
    assert not report["comparisons"]


def test_incomplete_steering_boundary() -> None:
    from tests.test_discovery_feedback import NOW, _fresh_summary, _make_minimal_db
    from forven.creation_research import (
        LIVE_ATTRIBUTION_SUMMARY_KEY,
        load_discovery_feedback,
    )

    conn = _make_minimal_db()
    for count in (7, 8):
        summary = _fresh_summary(
            by_family={"a": {"count": 10, "decay_count": count, "decay_bps": -75.0}}
        )
        conn.execute(
            "INSERT OR REPLACE INTO kv VALUES (?,?)",
            (LIVE_ATTRIBUTION_SUMMARY_KEY, json.dumps(summary)),
        )
        assert ("a" in load_discovery_feedback(conn, now=NOW)["family_decay"]) == (
            count == 8
        )


def test_old_and_new_holdout_keys_are_union_counted(forven_db: object) -> None:
    from forven.hypotheses import create_hypothesis
    from forven.robustness.engine import holdout_family_shots
    from tests.test_research_holdout import CUTOFF, _insert_holdout

    for i in range(2):
        sid = f"lineage-{i}"
        _insert_holdout(
            sid,
            status="succeeded",
            verdict="FAIL",
            family="first" if i == 0 else "second",
        )
        h = create_hypothesis(
            title=sid,
            market_thesis="crowded positions",
            mechanism="funding extremes",
            target_assets=["BTC/USDT"],
            target_timeframes=["4h"],
            source_type="agent_original",
        )
        with get_db() as conn:
            conn.execute(
                "UPDATE strategies SET hypothesis_id=? WHERE id=?", (h["id"], sid)
            )
    assert holdout_family_shots("first", CUTOFF) == 1
    assert holdout_family_shots("first", CUTOFF, strategy_id="lineage-0") == 2


def test_new_admission_proof_is_required(forven_db: object) -> None:
    from forven.live_attribution import build_attribution_report_from_conn
    from tests.test_live_attribution import _insert_backtest, _insert_strategy, NOW

    with get_db() as conn:
        _insert_strategy(conn, "S1")
        _insert_backtest(conn, "a", "S1", {"avg_trade_pct": 0.02})
        _insert_trade(
            conn,
            "L",
            "S1",
            extra_signal_data={"validation_result_id": "a", "admission_event_id": 123},
        )
        stats = build_attribution_report_from_conn(conn, now=NOW)
        assert stats["baseline_coverage"] == {"missing_admission_proof": 1}
        assert stats["by_strategy"]["S1"]["decay_count"] == 0


def test_preflight_does_not_read_reserved_bars(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace
    from forven.strategies.selection_preflight import preflight

    end = pd.Timestamp("2025-06-01", tz="UTC")
    monkeypatch.setattr(
        "forven.gauntlet.preview.generation_calendar",
        lambda *a, **kw: SimpleNamespace(validation_not_before=end),
    )

    def bars(asset: str, **kwargs: object) -> pd.DataFrame:
        assert pd.Timestamp(kwargs["end_date"]) == end - pd.Timedelta(hours=4)
        assert kwargs["offline_example"]
        return pd.DataFrame(
            dict(open=1.0, close=1.0, low=0.8, high=1.2, volume=30),
            index=pd.date_range(kwargs["start_date"], kwargs["end_date"], freq="4h"),
        )

    monkeypatch.setattr("forven.strategies.backtest.load_backtest_candles", bars)
    assert preflight("BTC/USDT", "4h", None, 90)["status"] == "ready"


def test_crossing_in_first_partial_bar_is_ambiguous(
    tmp_path: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pathlib import Path
    from forven import xs_momentum_paper as xs

    start = pd.Timestamp("2026-01-01 00:05", tz="UTC")
    end = start + timedelta(days=1)
    prices = pd.DataFrame(
        dict(
            timestamp=pd.date_range(start.floor("4h"), periods=6, freq="4h"),
            open=100.0,
            high=101.0,
            low=99.0,
            close=100.0,
        )
    )
    prices.loc[0, "low"] = 75.0
    monkeypatch.setattr(
        xs,
        "read_lake_files",
        lambda path, *a, **kw: prices if path.stem == "4h" else None,
    )
    with pytest.raises(ValueError, match="stop_path_missing"):
        xs._stop_path(Path(str(tmp_path)), "TEST", start, end, 1.0, 100.0, 0.2)
    prices.loc[0, "low"] = 99.0
    prices.loc[2, ["open", "low"]] = [71.0, 68.0]
    assert (
        xs._stop_path(Path(str(tmp_path)), "TEST", start, end, 1.0, 100.0, 0.2)[0]
        == 71.0
    )


def test_policy_freeze_preserves_first_decision_and_rejects_early_credit(
    forven_db: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import probation

    frozen = datetime(2026, 11, 10, tzinfo=timezone.utc)
    monkeypatch.setattr(probation, "_iso", lambda: frozen.isoformat())
    monkeypatch.setattr(
        probation,
        "_strategy_row",
        lambda sid: dict(
            stage_changed_at=(frozen - timedelta(days=30)).isoformat(),
            hypothesis_id=None,
        ),
    )
    monkeypatch.setattr(
        probation,
        "_binding",
        lambda row: ({"result_id": "B1", "timeframe": "4h"}, None),
    )
    monkeypatch.setattr(probation, "_confirmation_reference", lambda *args: None)
    entry = dict(
        strategy_id="S1",
        home_coin="BTC",
        confirmation={"matched": 0, "closed": 0, "mismatched": 0},
        slow=False,
        eligible=False,
        paper_days=30,
        failing=[{"key": "sample"}],
    )
    shadow_policy.freeze(entry, {})
    shadow_policy.freeze({**entry, "eligible": True, "failing": []}, {})
    with get_db() as conn:
        report = shadow_policy.summary(conn, frozen + timedelta(days=1))
        assert report["counts"] == {"observing": 1}
        assert report["arms"]["current"]["declined"] == 1
        assert report["cohorts"][0]["reason"] == ["sample"]
        assert shadow_policy.summary(conn, frozen + timedelta(days=31))["counts"] == {
            "no_observations": 1
        }


def test_corrupt_or_incomplete_funding_does_not_become_an_observation() -> None:
    from forven.scanner import _paper_holding_funding

    start = pd.Timestamp("2026-02-01", tz="UTC")
    end = start + pd.Timedelta(hours=8)
    frame = pd.DataFrame(
        dict(
            funding_rate=[0.001, 0.001],
            _funding_accrued_prior=[0.0, 0.004],
            _funding_covered_hours_prior=[0.0, 4.0],
        ),
        index=[start, end],
    )
    observed = {}
    assert not _paper_holding_funding(frame, "BTC", start, end, 4, observed)[1]
    assert observed["bar_timestamps_ms"] == [start.value // 1000000]
