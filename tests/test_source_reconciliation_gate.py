"""Tests for the source-reconciliation precompute job + the cache-only divergence
promotion gate (#26).

Covers the two halves of the design separately: (1) the out-of-band
``reconcile_one`` precompute (frame alignment, status classification), and (2) the
``_evaluate_source_divergence_gate`` cache-only read (disabled, fail-open, block,
staleness, threshold) — plus one end-to-end ``evaluate_promotion`` path proving the
gate actually blocks a paper promotion.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

from forven.db import get_db, kv_set
import forven.source_reconciliation as sr
from forven.policy import (
    _evaluate_source_divergence_gate,
    _extract_reason_code,
    evaluate_promotion,
)


def _hourly(n: int, start: str = "2026-01-01T00:00:00Z"):
    return pd.date_range(start=start, periods=n, freq="1h", tz="UTC")


def _lake_frame(closes: list[float], start: str = "2026-01-01T00:00:00Z") -> pd.DataFrame:
    """A lake-style frame: explicit tz-aware ``timestamp`` column (as load_parquet returns)."""
    ts = _hourly(len(closes), start)
    return pd.DataFrame(
        {
            "timestamp": ts,
            "open": closes,
            "high": [c * 1.001 for c in closes],
            "low": [c * 0.999 for c in closes],
            "close": closes,
            "volume": [10.0] * len(closes),
        }
    )


def _hl_frame(closes: list[float], start: str = "2026-01-01T00:00:00Z") -> pd.DataFrame:
    """A HyperLiquid-style frame: INDEXED by a tz-aware ``t`` (as fetch_hyperliquid_candles returns)."""
    ts = _hourly(len(closes), start)
    df = pd.DataFrame(
        {
            "open": closes,
            "high": [c * 1.001 for c in closes],
            "low": [c * 0.999 for c in closes],
            "close": closes,
            "volume": [10.0] * len(closes),
        },
        index=ts,
    )
    df.index.name = "t"
    return df


# --------------------------- frame alignment ---------------------------

def test_ts_close_frame_aligns_across_representations():
    """A lake (column-ts) and a HL (index-ts) frame must inner-join on timestamp."""
    lake = sr._ts_close_frame(_lake_frame([100.0, 101.0, 102.0]))
    live = sr._ts_close_frame(_hl_frame([100.0, 101.0, 102.0]))
    assert lake is not None and live is not None
    from forven.data import reconcile_close_prices

    metrics = reconcile_close_prices(lake, live)
    assert metrics["overlap_bars"] == 3
    assert metrics["max_divergence_pct"] == pytest.approx(0.0, abs=1e-9)


# --------------------------- reconcile_one ---------------------------

def _patch_sources(monkeypatch, lake_closes, hl_closes, source="binance", stored_closes=None):
    """Pin BOTH live-frame sources reconcile_one can use.

    reconcile_one prefers the STORED HyperLiquid venue series
    (forven.data.load_venue_frame, collected hourly by the venue-collect job) and
    only falls back to a live fetch when that series is missing or too short.
    Patching just the fetch leaves the stored path reading the real data lake,
    whose real timestamps never overlap these synthetic 2026-01-01 frames — every
    assertion then fails as 'insufficient_overlap'. ``stored_closes=None`` forces
    the live-fetch fallback; pass a list to exercise the stored-series path.
    """
    import forven.data as fdata
    import forven.market_data as md

    monkeypatch.setattr(sr, "load_parquet", lambda s, t: _lake_frame(lake_closes))
    monkeypatch.setattr(sr, "get_dataset_source", lambda s, t: source)
    monkeypatch.setattr(
        fdata,
        "load_venue_frame",
        lambda *a, **k: (None if stored_closes is None else _hl_frame(stored_closes)),
    )
    monkeypatch.setattr(md, "fetch_hyperliquid_candles", lambda coin, **kw: _hl_frame(hl_closes))


def test_reconcile_one_ok_low_divergence(monkeypatch):
    closes = [100.0 + i for i in range(50)]
    _patch_sources(monkeypatch, closes, closes)
    out = sr.reconcile_one("BTC/USDT", "1h", min_overlap_bars=20)
    assert out["status"] == "ok"
    assert out["overlap_bars"] == 50
    assert out["max_divergence_pct"] == pytest.approx(0.0, abs=1e-9)
    assert out["backtest_source"] == "binance"
    assert out["live_venue"] == "hyperliquid"


def test_reconcile_one_prefers_stored_venue_series_over_live_fetch(monkeypatch):
    """The stored HL venue series wins when it covers min_overlap_bars.

    Reconciliation should work from persisted closed-bar data and survive venue-API
    hiccups; the live fetch is only the fallback. Here the stored series diverges
    10% and the live fetch matches the lake exactly — reading the live fetch would
    report 0% and silently hide real divergence.
    """
    lake = [100.0 + i for i in range(50)]
    _patch_sources(monkeypatch, lake, hl_closes=lake, stored_closes=[c * 1.10 for c in lake])
    out = sr.reconcile_one("BTC/USDT", "1h", min_overlap_bars=20)
    assert out["status"] == "ok"
    assert out["max_divergence_pct"] == pytest.approx(10.0, rel=1e-3)


def test_reconcile_one_falls_back_to_live_fetch_when_stored_series_too_short(monkeypatch):
    """A stored series shorter than min_overlap_bars must not pre-empt the fetch."""
    lake = [100.0 + i for i in range(50)]
    _patch_sources(monkeypatch, lake, hl_closes=lake, stored_closes=lake[:5])
    out = sr.reconcile_one("BTC/USDT", "1h", min_overlap_bars=20)
    assert out["status"] == "ok"
    assert out["overlap_bars"] == 50


def test_reconcile_one_high_divergence(monkeypatch):
    lake = [100.0 + i for i in range(50)]
    live = [c * 1.10 for c in lake]  # 10% off everywhere
    _patch_sources(monkeypatch, lake, live)
    out = sr.reconcile_one("ETH/USDT", "1h", min_overlap_bars=20)
    assert out["status"] == "ok"
    assert out["max_divergence_pct"] == pytest.approx(10.0, rel=1e-3)


def test_reconcile_one_insufficient_overlap(monkeypatch):
    """Disjoint timestamp windows -> zero overlap -> insufficient (NOT a 0% pass)."""
    monkeypatch.setattr(sr, "load_parquet", lambda s, t: _lake_frame([100.0] * 30, start="2026-01-01T00:00:00Z"))
    monkeypatch.setattr(sr, "get_dataset_source", lambda s, t: "binance")
    import forven.market_data as md

    monkeypatch.setattr(md, "fetch_hyperliquid_candles", lambda coin, **kw: _hl_frame([100.0] * 30, start="2026-06-01T00:00:00Z"))
    out = sr.reconcile_one("SOL/USDT", "1h", min_overlap_bars=20)
    assert out["status"] == "insufficient_overlap"
    assert out["overlap_bars"] == 0


def test_reconcile_one_same_venue_short_circuits(monkeypatch):
    monkeypatch.setattr(sr, "get_dataset_source", lambda s, t: "hyperliquid")
    # Even if fetch would fail, same_venue returns before any fetch.
    out = sr.reconcile_one("BTC/USDT", "1h")
    assert out["status"] == "same_venue"


def test_reconcile_one_fetch_error(monkeypatch):
    """No stored venue series AND a failing live fetch -> fetch_error (not a pass)."""
    import forven.data as fdata
    import forven.market_data as md

    monkeypatch.setattr(sr, "load_parquet", lambda s, t: _lake_frame([100.0] * 30))
    monkeypatch.setattr(sr, "get_dataset_source", lambda s, t: "binance")
    # Without this the stored HL series (real lake data) satisfies the live side
    # and the fetch is never attempted, so the failure under test never happens.
    monkeypatch.setattr(fdata, "load_venue_frame", lambda *a, **k: None)

    def _boom(coin, **kw):
        raise RuntimeError("hyperliquid down")

    monkeypatch.setattr(md, "fetch_hyperliquid_candles", _boom)
    out = sr.reconcile_one("BTC/USDT", "1h")
    assert out["status"] == "fetch_error"


# --------------------------- the gate ---------------------------

def _settings(enabled=True, max_pct=2.0, block_when_missing=False, staleness_hours=24):
    return {
        "data_engine_settings": {
            "source_reconciliation": {
                "enabled": enabled,
                "max_divergence_pct": max_pct,
                "block_when_missing": block_when_missing,
                "staleness_hours": staleness_hours,
            }
        }
    }


def _seed_strategy(strategy_id="S-DIV", symbol="BTC/USDT", timeframe="1h", stage="gauntlet"):
    with get_db() as conn:
        conn.execute(
            "INSERT INTO strategies (id, name, type, symbol, timeframe, status, stage, source)"
            " VALUES (?, 'Div Test', 't', ?, ?, 'active', ?, 'test')",
            (strategy_id, symbol, timeframe, stage),
        )


def _seed_divergence(symbol, timeframe, *, status="ok", max_pct=0.3, checked_at=None):
    checked_at = checked_at or datetime.now(timezone.utc).isoformat()
    kv_set(
        sr.divergence_key(symbol, timeframe),
        {
            "symbol": symbol.upper(),
            "timeframe": timeframe.lower(),
            "backtest_source": "binance",
            "live_venue": "hyperliquid",
            "overlap_bars": 480,
            "max_divergence_pct": max_pct,
            "mean_divergence_pct": max_pct / 3.0,
            "status": status,
            "checked_at": checked_at,
            "last_common_close_at": checked_at,
            "lookback_bars": 500,
        },
    )


def test_gate_disabled_allows(forven_db):
    _seed_strategy()
    ok, reason = _evaluate_source_divergence_gate("S-DIV", _settings(enabled=False))
    assert ok is True
    assert "disabled" in reason


def test_gate_missing_fail_open(forven_db):
    _seed_strategy()
    ok, reason = _evaluate_source_divergence_gate("S-DIV", _settings())
    assert ok is True
    assert "unavailable" in reason


def test_gate_missing_blocks_when_block_when_missing(forven_db):
    _seed_strategy()
    ok, reason = _evaluate_source_divergence_gate("S-DIV", _settings(block_when_missing=True))
    assert ok is False
    assert "pending" in reason


def test_gate_missing_blocks_by_default_when_setting_is_omitted(forven_db):
    _seed_strategy()
    settings = _settings()
    del settings["data_engine_settings"]["source_reconciliation"]["block_when_missing"]

    ok, reason = _evaluate_source_divergence_gate("S-DIV", settings)

    assert ok is False
    assert "pending" in reason


def test_gate_blocks_high_divergence(forven_db):
    _seed_strategy()
    _seed_divergence("BTC/USDT", "1h", status="ok", max_pct=5.0)
    ok, reason = _evaluate_source_divergence_gate("S-DIV", _settings(max_pct=2.0))
    assert ok is False
    assert "divergence" in reason.lower()
    assert "5.00%" in reason


def test_gate_allows_low_divergence(forven_db):
    _seed_strategy()
    _seed_divergence("BTC/USDT", "1h", status="ok", max_pct=0.3)
    ok, reason = _evaluate_source_divergence_gate("S-DIV", _settings(max_pct=2.0))
    assert ok is True
    assert "within" in reason


def test_gate_insufficient_overlap_treated_as_missing(forven_db):
    _seed_strategy()
    _seed_divergence("BTC/USDT", "1h", status="insufficient_overlap", max_pct=0.0)
    ok, _ = _evaluate_source_divergence_gate("S-DIV", _settings())
    assert ok is True  # fail-open, NOT a 0% pass


def test_gate_stale_payload_fails_open(forven_db):
    _seed_strategy()
    old = (datetime.now(timezone.utc) - timedelta(hours=48)).isoformat()
    _seed_divergence("BTC/USDT", "1h", status="ok", max_pct=9.0, checked_at=old)
    ok, reason = _evaluate_source_divergence_gate("S-DIV", _settings(max_pct=2.0, staleness_hours=24))
    # Stale -> treated as missing -> fail-open (does NOT block despite 9% > 2%).
    assert ok is True
    assert "stale" in reason


def test_gate_unparseable_timestamp_blocks_when_missing_is_strict(forven_db):
    _seed_strategy()
    _seed_divergence("BTC/USDT", "1h", status="ok", max_pct=0.3, checked_at="not-a-time")

    ok, reason = _evaluate_source_divergence_gate(
        "S-DIV",
        _settings(block_when_missing=True),
    )

    assert ok is False
    assert "unparseable timestamp" in reason


def test_reason_code_divergence():
    assert _extract_reason_code("Source price divergence 5.00% exceeds 2.00%") == "source_divergence_reject"


# --------------------------- settings plumbing ---------------------------

def test_resolve_min_overlap_reads_setting(monkeypatch):
    """The min_overlap_bars setting is live, not a dead knob."""
    from types import SimpleNamespace
    import forven.dataeng.settings as de

    monkeypatch.setattr(
        de, "load_data_engine_settings",
        lambda: SimpleNamespace(source_reconciliation={"min_overlap_bars": 99}),
    )
    assert sr._resolve_min_overlap_bars() == 99


def test_resolve_min_overlap_falls_back_on_error(monkeypatch):
    import forven.dataeng.settings as de

    def _boom():
        raise RuntimeError("settings unavailable")

    monkeypatch.setattr(de, "load_data_engine_settings", _boom)
    assert sr._resolve_min_overlap_bars() == sr._MIN_OVERLAP_BARS


def test_evaluate_promotion_blocks_paper_on_divergence(forven_db):
    """End-to-end: a gauntlet->paper promotion is blocked when divergence is high."""
    _seed_strategy(stage="gauntlet")
    _seed_divergence("BTC/USDT", "1h", status="ok", max_pct=7.5)
    kv_set("forven:settings", _settings(max_pct=2.0))
    ok, reason = evaluate_promotion("S-DIV", "gauntlet", "paper")
    assert ok is False
    assert "divergence" in reason.lower()


def test_evaluate_promotion_divergence_gate_inert_when_disabled(forven_db):
    """With the feature off, the divergence gate never blocks (proves default-inert)."""
    _seed_strategy(stage="gauntlet")
    _seed_divergence("BTC/USDT", "1h", status="ok", max_pct=99.0)
    kv_set("forven:settings", _settings(enabled=False))
    # The divergence gate must not be the blocker; whatever the downstream gauntlet
    # gate decides, the reason must not be a divergence rejection.
    ok, reason = evaluate_promotion("S-DIV", "gauntlet", "paper")
    assert "divergence" not in reason.lower()


# --------------------------- rejection-record hygiene ---------------------------
# PR-60 verification archived a HEALTHY gauntlet strategy in ~2 minutes: the
# Forge status endpoint (polled every 10s per open detail page) evaluated the
# gate with record_rejection=False, but the divergence gate logged rejections
# unconditionally, and "pending (no data)" text-matched the COUNTING
# source_divergence_reject code — 4 page views + 1 promote = 5x = auto-archive.


def _rejection_rows(strategy_id):
    with get_db() as conn:
        return conn.execute(
            "SELECT reason_code FROM gate_rejections WHERE strategy_id = ?",
            (strategy_id,),
        ).fetchall()


def _stage(strategy_id):
    with get_db() as conn:
        row = conn.execute(
            "SELECT stage FROM strategies WHERE id = ?", (strategy_id,)
        ).fetchone()
    return row["stage"] if row else None


def test_reason_code_pending_is_evidence_absence():
    from forven.policy import _EVIDENCE_ABSENCE_REASON_CODES

    code = _extract_reason_code(
        "Source reconciliation pending (no data) — divergence not yet computed for BTC 1h"
    )
    assert code == "source_reconciliation_pending"
    assert code in _EVIDENCE_ABSENCE_REASON_CODES
    # The measured-divergence rejection keeps its counting code.
    assert (
        _extract_reason_code("Source price divergence max 5.00% (mean 1.20%) exceeds 2.00%")
        == "source_divergence_reject"
    )


def test_read_only_evaluations_never_record_divergence_rejections(forven_db):
    """record_rejection=False evaluations must leave NO gate_rejections rows and
    must never move the strategy — regardless of how often the UI polls."""
    _seed_strategy(stage="gauntlet")
    kv_set("forven:settings", _settings(block_when_missing=True))
    for _ in range(6):
        ok, reason = evaluate_promotion("S-DIV", "gauntlet", "paper", record_rejection=False)
        assert ok is False
        assert "source reconciliation pending" in reason.lower()
    assert _rejection_rows("S-DIV") == []
    assert _stage("S-DIV") == "gauntlet"


def test_recorded_pending_rejections_never_auto_archive(forven_db):
    """Recorded pending rejections (real promote attempts) use the counter-exempt
    evidence-absence code, so repeated attempts stay in gauntlet."""
    _seed_strategy(stage="gauntlet")
    kv_set("forven:settings", _settings(block_when_missing=True))
    for _ in range(6):
        ok, _ = evaluate_promotion("S-DIV", "gauntlet", "paper", record_rejection=True)
        assert ok is False
    rows = _rejection_rows("S-DIV")
    assert len(rows) == 6
    assert {r["reason_code"] for r in rows} == {"source_reconciliation_pending"}
    assert _stage("S-DIV") == "gauntlet"


def test_measured_divergence_rejection_still_counts(forven_db):
    """A MEASURED divergence above threshold keeps feeding the repeated-failure
    counter — only evidence-absence was exempted."""
    _seed_strategy(stage="gauntlet")
    _seed_divergence("BTC/USDT", "1h", status="ok", max_pct=7.5)
    kv_set("forven:settings", _settings(max_pct=2.0))
    ok, _ = evaluate_promotion("S-DIV", "gauntlet", "paper", record_rejection=True)
    assert ok is False
    assert {r["reason_code"] for r in _rejection_rows("S-DIV")} == {"source_divergence_reject"}


# --------------------------- coverage asymmetry (job discovery) ---------------------------
# The precompute job originally scanned only capital-bearing stages, but the gate
# fires at gauntlet->paper for pairs that may not be covered yet (a quick_screen
# strategy one promotion from gauntlet, or a gauntlet pair whose symbol has no
# prior capital strategy). Those pairs then hit the gate with no reading and stick
# on "Source reconciliation pending" forever, with nothing telling the operator the
# blocker is JOB COVERAGE, not divergence. The job now (a) discovers pre-capital
# pipeline pairs too (capital pairs ordered first under the cap) and (b) names any
# uncovered active-pipeline pair after each sweep.


def _activity_rows(source="data"):
    with get_db() as conn:
        return conn.execute(
            "SELECT level, message, data FROM activity_log WHERE source = ? ORDER BY id",
            (source,),
        ).fetchall()


def test_quick_screen_pair_enters_the_sweep_plan(forven_db):
    """A quick_screen strategy's (symbol, timeframe) must be discovered for
    reconciliation — it is one promotion from the gate that reads the reading."""
    _seed_strategy(strategy_id="S-QS", symbol="LINK/USDT", timeframe="4h", stage="quick_screen")
    pairs = sr._active_symbol_timeframes(limit=200)
    assert ("LINK/USDT", "4h") in pairs


def test_capital_pairs_win_under_the_cap(forven_db):
    """Under a tight pair cap, capital-bearing stages are reconciled FIRST so a
    quick_screen pair never starves a paper pair of its reading."""
    _seed_strategy(strategy_id="S-PAPER", symbol="BTC/USDT", timeframe="1h", stage="paper")
    _seed_strategy(strategy_id="S-QS", symbol="ETH/USDT", timeframe="1h", stage="quick_screen")
    # limit=1 must keep the capital-bearing (paper) pair, not the quick_screen one.
    pairs = sr._active_symbol_timeframes(limit=1)
    assert pairs == [("BTC/USDT", "1h")]


def test_symbol_held_in_both_capital_and_precapital_counts_as_capital(forven_db):
    """A pair present in BOTH a capital stage and quick_screen collapses to its
    capital priority, so it is never dropped in favour of a pure-precapital pair."""
    _seed_strategy(strategy_id="S-PAPER", symbol="BTC/USDT", timeframe="1h", stage="paper")
    _seed_strategy(strategy_id="S-QS-DUP", symbol="BTC/USDT", timeframe="1h", stage="quick_screen")
    _seed_strategy(strategy_id="S-QS-OTHER", symbol="ETH/USDT", timeframe="1h", stage="quick_screen")
    pairs = sr._active_symbol_timeframes(limit=1)
    assert pairs == [("BTC/USDT", "1h")]


def test_coverage_gap_warns_on_uncovered_pipeline_pair(forven_db, monkeypatch):
    """An active-pipeline pair with NO stored reading produces the coverage-gap
    warning (log.warning + a 'coverage_gap' activity row), so 'pending' blockers
    read as a coverage problem, not divergence."""
    _seed_strategy(strategy_id="S-GAP", symbol="DOGE/USDT", timeframe="1h", stage="quick_screen")
    # Neutralize the actual reconcile so the test is deterministic and offline: the
    # pair is discovered but no reading is written, leaving a coverage gap.
    monkeypatch.setattr(
        sr, "reconcile_one",
        lambda *a, **k: {"status": "fetch_error", "symbol": a[0], "timeframe": a[1]},
    )
    monkeypatch.setattr(sr, "kv_set_best_effort", lambda *a, **k: True)  # persist nothing

    summary = sr.run_source_reconciliation_job()

    assert summary["coverage_gaps"] >= 1
    gap_rows = [r for r in _activity_rows("data")
                if "source_reconciliation_coverage_gap" in str(r["data"] or "")]
    assert len(gap_rows) == 1
    assert gap_rows[0]["level"] == "warning"
    assert "DOGE/USDT" in gap_rows[0]["message"]


def test_no_coverage_gap_when_reading_exists(forven_db):
    """A pair WITH a stored reading is not a coverage gap — no gap warning."""
    _seed_strategy(strategy_id="S-COV", symbol="BTC/USDT", timeframe="1h", stage="gauntlet")
    _seed_divergence("BTC/USDT", "1h", status="ok", max_pct=0.3)

    gaps = sr._coverage_gap_pairs()

    assert ("BTC/USDT", "1h") not in gaps


# --------------------------- legacy symbol spellings ---------------------------
# Paper strategies minted before mint-time normalisation store 'ETH' / 'SOL'. The
# sweep reconciled those spellings as-is, found no lake series, and wrote a
# permanent fetch_error under 'ETH:15m' that held them at the paper->live gate.


def test_bare_symbol_strategy_reads_the_pair_reading(forven_db):
    _seed_strategy(strategy_id="S-BARE", symbol="ETH", timeframe="15m", stage="paper")
    _seed_divergence("ETH/USDT", "15m", status="ok", max_pct=0.3)

    ok, reason = _evaluate_source_divergence_gate("S-BARE", _settings(block_when_missing=True))

    assert ok is True
    assert "within" in reason


def test_sweep_plan_merges_symbol_spellings(forven_db):
    _seed_strategy(strategy_id="S-BARE", symbol="ETH", timeframe="15m", stage="paper")
    _seed_strategy(strategy_id="S-PAIR", symbol="ETH/USDT", timeframe="15m", stage="quick_screen")
    _seed_strategy(strategy_id="S-DASH", symbol="SOL-USDT", timeframe="4h", stage="gauntlet")

    pairs = sr._active_symbol_timeframes(limit=200)

    assert pairs == [("ETH/USDT", "15m"), ("SOL/USDT", "4h")]
    assert sorted(sr._coverage_gap_pairs()) == sorted(pairs)


def test_only_distinct_valid_closed_candles_establish_overlap(monkeypatch: pytest.MonkeyPatch) -> None:
    import forven.data as data

    current = pd.Timestamp.now(tz="UTC").floor("h")
    stamps = [current - pd.Timedelta(hours=i) for i in (6, 5, 4, 3, 2, 1, 0)]
    lake = pd.DataFrame({"timestamp": stamps, "close": [100.0] * len(stamps)})
    venue = pd.DataFrame({"timestamp": stamps, "close": [100.0, 100.1, float("inf"), 0, -1, 100.0, 200.0]})
    monkeypatch.setattr(sr, "load_parquet", lambda *args: lake)
    monkeypatch.setattr(sr, "get_dataset_source", lambda *args: "binance")
    monkeypatch.setattr(data, "load_venue_frame", lambda *args: pd.concat([venue] * 4))
    comparison = sr.reconcile_one("BTC/USDT", "1h", min_overlap_bars=4)
    assert comparison["status"] == "insufficient_overlap"
    assert comparison["overlap_bars"] == 3
    assert comparison["max_divergence_pct"] == pytest.approx(.1)
    assert pd.Timestamp(comparison["last_common_close_at"]) == current


def test_unrepresentable_price_gap_waits_for_a_new_measurement(forven_db: object) -> None:
    from forven.db import kv_get

    _seed_strategy()
    _seed_divergence("BTC/USDT", "1h")
    key = sr.divergence_key("BTC", "1h")
    kv_set(key, {**kv_get(key), "max_divergence_pct": 10**400})
    ok, reason = _evaluate_source_divergence_gate("S-DIV", _settings(block_when_missing=True))
    assert ok is False and reason.reason_code == "source_reconciliation_pending"


@pytest.mark.parametrize("age", [None, 25, -1])
def test_a_recent_worker_timestamp_cannot_refresh_old_prices(forven_db: object, age: int | None) -> None:
    from forven.db import kv_get

    _seed_strategy()
    _seed_divergence("BTC/USDT", "1h")
    key = sr.divergence_key("BTC", "1h")
    observation = kv_get(key)
    if age is None:
        observation.pop("last_common_close_at")
    else:
        observation["last_common_close_at"] = (datetime.now(timezone.utc) - timedelta(hours=age)).isoformat()
    kv_set(key, observation)
    ok, reason = _evaluate_source_divergence_gate("S-DIV", _settings(block_when_missing=True))
    assert ok is False and reason.reason_code == "source_reconciliation_pending"
