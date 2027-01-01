"""LIVE-ADMIT-1: going live must not create entry refusals the backtest never had."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from forven.db import create_strategy_container, get_db, kv_set
from forven.exchange.risk import coin_side_conflicts as conflicts
from forven.exchange.risk import go_live_refusal, strategy_sides
from forven.exchange.risk import live_capacity_report as capacity_report

BOOK_SETTINGS = {
    "live_books_enabled": True,
    "hyperliquid_long_book_address": "0x" + "1" * 40,
    "hyperliquid_short_book_address": "0x" + "2" * 40,
}


def _strategy(conn, symbol: str, trade_mode: str = "both", stage: str = "live_graduated", period: int = 20) -> str:
    sid, _, _ = create_strategy_container(
        conn, name=f"{symbol}-{trade_mode}-{period}", type_="donchian_breakout", symbol=symbol,
        timeframe="1h", params={"period": period, "trade_mode": trade_mode}, stage=stage,
    )
    return sid


def _traded_fraction(conn, sid: str, fraction: float) -> None:
    conn.execute(
        "INSERT INTO trades (id, strategy, strategy_id, asset, direction, status, execution_type, signal_data) "
        "VALUES (?, ?, ?, 'BTC', 'long', 'CLOSED', 'paper', ?)",
        (f"T-{sid}-{fraction}", sid, sid, json.dumps({"kernel_size_fraction": fraction})),
    )


def _wallets(long_usd: float, short_usd: float) -> None:
    kv_set("forven:settings", BOOK_SETTINGS)
    kv_set("daemon_state", {
        "account_equity": long_usd + short_usd,
        "exchange_account": {"source": "books_only", "books": {"long": long_usd, "short": short_usd}},
    })


def test_strategy_sides():
    assert strategy_sides({"trade_mode": "long_only"}) == {"long"}
    assert strategy_sides({"trade_mode": "short_only"}) == {"short"}
    assert strategy_sides({"trade_mode": "both"}) == {"long", "short"}
    assert strategy_sides({}) == {"long", "short"}


def test_conflicts_need_the_same_coin_and_a_shared_side():
    members = [
        {"strategy_id": "A", "coin": "BTC", "sides": frozenset({"long", "short"})},
        {"strategy_id": "B", "coin": "BTC", "sides": frozenset({"long"})},
        {"strategy_id": "C", "coin": "ETH", "sides": frozenset({"long"})},
        {"strategy_id": "D", "coin": "ETH", "sides": frozenset({"short"})},
    ]
    assert conflicts(members) == [{"coin": "BTC", "sides": ["long"], "strategy_ids": ["A", "B"]}]


def test_trade_size_history_looks_up_the_effective_strategy(forven_db: Path) -> None:
    """A capacity check must not read every unrelated trade for every member."""
    from forven.exchange.risk import _max_traded_size_fraction

    with get_db() as conn:
        conn.execute("""
            WITH RECURSIVE history(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM history WHERE n<4096)
            INSERT INTO trades(id, strategy, strategy_id, asset, direction, status, execution_type, signal_data)
            SELECT 'historical-'||n, 'target', 'other', 'BTC', 'long', 'CLOSED', 'paper',
                   '{"kernel_size_fraction":1}' FROM history
        """)
        _traded_fraction(conn, "target", 0.2)
        conn.execute("""
            INSERT INTO trades(id, strategy, asset, direction, status, execution_type, signal_data)
            VALUES ('legacy', 'target', 'BTC', 'long', 'CLOSED', 'paper', '{"kernel_size_fraction":0.5}')
        """)
        # A full scan takes over 16,000 instructions on this history.
        conn.set_progress_handler(lambda: 1, 2000)
        try:
            assert _max_traded_size_fraction(conn, "target") == 0.5
            assert _max_traded_size_fraction(conn, "unseen") == 1.0
        finally:
            conn.set_progress_handler(None, 0)


def test_capacity_report_counts_each_coin_once_per_wallet(forven_db):
    _wallets(long_usd=500.0, short_usd=500.0)
    with get_db() as conn:
        btc_a = _strategy(conn, "BTC/USDT", period=20)
        btc_b = _strategy(conn, "BTC/USDT", "long_only", period=21)
        sol = _strategy(conn, "SOL/USDT", "short_only")
        _traded_fraction(conn, btc_a, 0.5)
        _traded_fraction(conn, btc_b, 0.8)
        _traded_fraction(conn, sol, 0.25)
        report = capacity_report(conn)

    wallets = {w["wallet"]: w for w in report["wallets"]}
    slice_usd = 1000.0 / 3
    assert report["slice_usd"] == pytest.approx(slice_usd, abs=0.01)
    # long: one BTC position at most, the larger claimant (0.8) counts
    assert wallets["long"]["worst_case_margin_usd"] == pytest.approx(slice_usd * 0.8, abs=0.01)
    # short: BTC (only btc_a can short) + SOL
    assert wallets["short"]["worst_case_margin_usd"] == pytest.approx(slice_usd * (0.5 + 0.25), abs=0.01)
    assert wallets["long"]["capacity_usd"] == pytest.approx(400.0)
    assert not wallets["long"]["over_capacity"]
    assert report["conflicts"] == [{"coin": "BTC", "sides": ["long"], "strategy_ids": sorted([btc_a, btc_b])}]


def test_strategies_with_unknown_coins_each_count_toward_the_wallet(forven_db):
    _wallets(long_usd=500.0, short_usd=500.0)
    with get_db() as conn:
        for sid in ("S-A", "S-B"):
            conn.execute(
                "INSERT INTO strategies (id, name, stage, symbol, params) VALUES (?, ?, 'live_graduated', '', ?)",
                (sid, sid, json.dumps({"trade_mode": "long_only"})),
            )
            _traded_fraction(conn, sid, 0.5)
        report = capacity_report(conn)

    long_wallet = next(w for w in report["wallets"] if w["wallet"] == "long")
    assert long_wallet["worst_case_margin_usd"] == pytest.approx(2 * 500.0 * 0.5)
    assert report["conflicts"] == []


def test_untraded_strategy_is_sized_at_its_full_slice(forven_db):
    _wallets(long_usd=300.0, short_usd=300.0)
    with get_db() as conn:
        _strategy(conn, "BTC/USDT", "long_only")
        eth = _strategy(conn, "ETH/USDT", "long_only", stage="paper")
        refusal = go_live_refusal(conn, eth)

    # two long-only strategies at $300 each would tie up $600 against $240; the
    # wallet needs $750 of equity for an 80% limit to cover it, $450 more
    assert refusal and "long wallet could need $600" in refusal and "Add about $450" in refusal


def test_capacity_is_skipped_when_wallet_balances_are_unknown(forven_db):
    kv_set("forven:settings", BOOK_SETTINGS)
    with get_db() as conn:
        _strategy(conn, "BTC/USDT")
        eth = _strategy(conn, "ETH/USDT", stage="paper")
        report = capacity_report(conn, candidate_id=eth)
        refusal = go_live_refusal(conn, eth)

    assert all(w["worst_case_margin_usd"] is None for w in report["wallets"])
    assert refusal is None


def test_slices_shrink_so_the_worst_case_fits_each_wallet(forven_db):
    """CAP-FIT-1: an over-committed cohort trades smaller instead of being refused."""
    from forven.exchange.risk import live_equity_slice

    _wallets(long_usd=300.0, short_usd=300.0)
    with get_db() as conn:
        _strategy(conn, "BTC/USDT", "long_only", period=20)
        _strategy(conn, "ETH/USDT", "long_only", period=21)
        report = capacity_report(conn)

    # full slice $300 each: long worst case $600 vs a $240 limit -> scale 0.4
    assert report["capacity_scale"] == pytest.approx(0.4)
    slice_usd, meta = live_equity_slice(600.0)
    assert slice_usd == pytest.approx(120.0)
    assert meta["capacity_scale"] == pytest.approx(0.4)


def test_slices_are_unscaled_when_the_cohort_fits(forven_db):
    from forven.exchange.risk import live_equity_slice

    _wallets(long_usd=500.0, short_usd=500.0)
    with get_db() as conn:
        for period, coin in ((20, "BTC/USDT"), (21, "ETH/USDT")):
            _traded_fraction(conn, _strategy(conn, coin, "long_only", period=period), 0.3)

    slice_usd, meta = live_equity_slice(1_000.0)
    assert slice_usd == pytest.approx(500.0)  # worst case $300 of margin fits $400
    assert meta["capacity_scale"] == 1.0


def _promote(sid: str, **kwargs) -> dict:
    import forven.brain as brain

    return brain.transition_stage(sid, "live_graduated", reason="test", actor="api", **kwargs)


def test_forced_go_live_is_refused_on_a_coin_side_conflict(forven_db):
    _wallets(long_usd=5_000.0, short_usd=5_000.0)
    with get_db() as conn:
        live_btc = _strategy(conn, "BTC/USDT", period=20)
        candidate = _strategy(conn, "BTC/USDT", "long_only", stage="paper", period=30)

    result = _promote(candidate, force=True)

    assert result.get("to") != "live_graduated"
    assert result.get("reason_code") == "live_admission"
    assert f"{live_btc} already trades BTC long live" in (result.get("blocked_reason") or "")


def test_forced_go_live_without_conflicts_or_shortfall_still_requires_probation(forven_db):
    _wallets(long_usd=5_000.0, short_usd=5_000.0)
    with get_db() as conn:
        live_btc = _strategy(conn, "BTC/USDT", "long_only", period=20)
        candidate = _strategy(conn, "ETH/USDT", "short_only", stage="paper", period=30)
        for sid in (live_btc, candidate):
            _traded_fraction(conn, sid, 0.5)
        assert go_live_refusal(conn, candidate) is None

    result = _promote(candidate, force=True)

    assert result["to"] == "paper" and result["reason_code"] == "probation_required"
    with get_db() as conn:
        assert conn.execute("SELECT stage FROM strategies WHERE id=?", (candidate,)).fetchone()[0] == "paper"
        assert not conn.execute("SELECT 1 FROM strategy_probation WHERE strategy_id=?", (candidate,)).fetchone()


def test_opposite_sides_on_one_coin_do_not_conflict(forven_db):
    _wallets(long_usd=5_000.0, short_usd=5_000.0)
    with get_db() as conn:
        live_btc = _strategy(conn, "BTC/USDT", "long_only", period=20)
        candidate = _strategy(conn, "BTC/USDT", "short_only", stage="paper", period=30)
        for sid in (live_btc, candidate):
            _traded_fraction(conn, sid, 0.5)
        assert go_live_refusal(conn, candidate) is None


def test_probation_entry_replaces_the_live_gate_but_keeps_admission(forven_db, monkeypatch, probation_context):
    """forven.probation: its own entry check stands in for the full live gate and the
    GO LIVE approval; the live admission check (coin/side, wallet room) still runs."""
    import forven.brain as brain

    def _no_gate(*args, **kwargs):
        raise AssertionError("probation entry must not run the full live gate")

    monkeypatch.setattr(brain, "evaluate_promotion", _no_gate)
    monkeypatch.setattr(brain, "verify_backtest_exists_for_stage_transition", lambda sid, stage: (True, "ok"))
    monkeypatch.setattr("forven.strategies.registry.runtime_unloadable_reason", lambda *a: None)
    _wallets(long_usd=5_000.0, short_usd=5_000.0)
    with get_db() as conn:
        live_btc = _strategy(conn, "BTC/USDT", "long_only", period=20)
        candidate = _strategy(conn, "ETH/USDT", "long_only", stage="paper", period=30)
        blocked = _strategy(conn, "BTC/USDT", "long_only", stage="paper", period=40)
        for sid in (live_btc, candidate, blocked):
            _traded_fraction(conn, sid, 0.2)

    result = brain.transition_stage(
        candidate, "live_graduated", reason="probation", actor="probation", probation_entry=True,
        probation_context=probation_context(candidate),
    )
    assert result.get("to") == "live_graduated", result
    from forven import probation

    assert probation.order_scale(candidate)[0] == probation.knobs()["start_size_pct"] / 100
    assert probation.get_record(candidate)["history"][-1]["event"] == "started"

    result = brain.transition_stage(
        blocked, "live_graduated", reason="probation", actor="probation", probation_entry=True,
        probation_context=probation_context(blocked),
    )
    assert result.get("reason_code") == "live_admission"


def test_probation_counts_at_the_size_it_trades(forven_db):
    """PROBATION-CAP-1: a strategy in live probation holds only the margin its
    reduced orders can use, and a probation entrant is admitted at its start size."""
    _wallets(long_usd=300.0, short_usd=300.0)
    with get_db() as conn:
        held = _strategy(conn, "BTC/USDT", "long_only")
        eth = _strategy(conn, "ETH/USDT", "long_only", stage="paper")
        # Full size: two long-only strategies at $300 each need $600 against $240.
        assert go_live_refusal(conn, eth)
        conn.execute(
            "INSERT INTO strategy_probation (strategy_id, state, size_pct, size_locked, updated_at) "
            "VALUES (?, 'active', 25, 0, '2026-10-21')",
            (held,),
        )
        long_wallet = next(w for w in capacity_report(conn)["wallets"] if w["wallet"] == "long")
        assert long_wallet["worst_case_margin_usd"] == pytest.approx(600.0 * 0.25)
        # $75 held + ETH entering at 25% ($75) fits the $240 limit.
        assert go_live_refusal(conn, eth, candidate_weight=0.25) is None
        assert go_live_refusal(conn, eth)  # at full size it still would not


def test_probation_admission_rollback_and_concurrent_retry(forven_db, monkeypatch, probation_context):
    """Exercise the actual lifecycle transaction and its late version check."""
    import sqlite3
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from forven import brain, probation

    monkeypatch.setattr(brain, "verify_backtest_exists_for_stage_transition", lambda *a: (True, "ok"))
    monkeypatch.setattr("forven.strategies.registry.runtime_unloadable_reason", lambda *a: None)
    _wallets(long_usd=5_000.0, short_usd=5_000.0)
    with get_db() as conn:
        sid = _strategy(conn, "ETH/USDT", "long_only", stage="paper", period=30)
        _traded_fraction(conn, sid, 0.2)
        conn.execute("CREATE TRIGGER abort_admission AFTER INSERT ON strategy_probation "
                     "BEGIN SELECT RAISE(ABORT, 'interrupted admission'); END")

    context = probation_context(sid)

    def admit():
        return brain.transition_stage(sid, "live_graduated", actor="probation", probation_entry=True,
                                      probation_context=context)

    with pytest.raises(sqlite3.IntegrityError, match="interrupted admission"):
        admit()
    with get_db() as conn:
        assert conn.execute("SELECT stage FROM strategies WHERE id=?", (sid,)).fetchone()[0] == "paper"
        conn.execute("DROP TRIGGER abort_admission")
    assert probation.get_record(sid) is None
    barrier = Barrier(2, timeout=10)

    def concurrent_check(conn, *args, **kwargs):
        if not conn.in_transaction:
            barrier.wait()
        return go_live_refusal(conn, *args, **kwargs)

    monkeypatch.setattr("forven.exchange.risk.go_live_refusal", concurrent_check)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(admit) for _ in range(2)]
        assert all(job.result()["to"] == "live_graduated" for job in futures)
    assert admit()["to"] == "live_graduated"
    assert len(probation.get_record(sid)["history"]) == 1
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM strategy_events WHERE strategy_id=? "
                            "AND from_state='paper' AND to_state='live_graduated'", (sid,)).fetchone()[0] == 1


def test_concurrent_probation_starts_share_one_wallet_budget(forven_db, monkeypatch, probation_context):
    """Both candidates fit individually. Only one may commit against the same spare capacity."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from forven import brain, probation

    monkeypatch.setattr(brain, "verify_backtest_exists_for_stage_transition", lambda *a: (True, "ok"))
    monkeypatch.setattr("forven.strategies.registry.runtime_unloadable_reason", lambda *a: None)
    # Long cap = $144. At 25% size one long uses $125, two would use $166.67.
    _wallets(long_usd=180.0, short_usd=820.0)
    size = probation.knobs()["start_size_pct"]
    with get_db() as conn:
        short = _strategy(conn, "BTC/USDT", "short_only")
        _traded_fraction(conn, short, 0.1)
        candidates = [_strategy(conn, symbol, "long_only", stage="paper") for symbol in ("ETH/USDT", "SOL/USDT")]
        for sid in candidates:
            assert go_live_refusal(conn, sid, candidate_weight=size / 100) is None
    contexts = {sid: probation_context(sid) for sid in candidates}

    both_checked = Barrier(2, timeout=10)

    def check_capacity(conn, strategy_id, candidate_weight=None):
        refusal = go_live_refusal(conn, strategy_id, candidate_weight=candidate_weight)
        # Synchronize the preliminary reads only. Never wait while holding the writer lock.
        if not conn.in_transaction:
            both_checked.wait()
        return refusal

    monkeypatch.setattr("forven.exchange.risk.go_live_refusal", check_capacity)

    def admit(sid):
        return brain.transition_stage(sid, "live_graduated", actor="probation", probation_entry=True,
                                      probation_context=contexts[sid])

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(admit, candidates))
    assert sorted(result["to"] for result in results) == ["live_graduated", "paper"], results
    rejected = next(result for result in results if result["to"] == "paper")
    assert rejected["reason_code"] == "live_admission"
    assert probation.get_record(rejected["strategy_id"]) is None
    with get_db() as conn:
        assert not any(w["over_capacity"] for w in capacity_report(conn)["wallets"])
        assert conn.execute("SELECT COUNT(*) FROM strategy_probation").fetchone()[0] == 1
