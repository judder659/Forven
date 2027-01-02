"""Isolated tests for the built-in shared-capital live pool (forven/live_pool.py)."""

from __future__ import annotations

from decimal import Decimal
import pytest

from forven import live_netting, shared_pool as live_pool


def test_sizing_amount_across_balances() -> None:
    cfg = {"live_allocator": "pool"}
    assert live_pool.sizing_amount(20, cfg) == Decimal("18.0")
    assert live_pool.sizing_amount(50, cfg) == Decimal("45.0")
    assert live_pool.sizing_amount(100, cfg) == Decimal("90.0")
    assert live_pool.sizing_amount(Decimal("138.88"), cfg) < Decimal("125")
    assert live_pool.sizing_amount(Decimal("138.89"), cfg) == Decimal("125")
    assert live_pool.sizing_amount(250, cfg) == Decimal("125")
    assert live_pool.sizing_amount(500, cfg) == Decimal("125")
    assert live_pool.sizing_amount(Decimal("625.00"), cfg) == Decimal("125")
    assert live_pool.sizing_amount(1000, cfg) == Decimal("200.00")
    assert live_pool.sizing_amount(10000, cfg) == Decimal("2000.00")


def test_slippage_collar_bounds() -> None:
    assert live_pool.slippage_collar(Decimal("0.005")) == Decimal("0.001")
    assert live_pool.slippage_collar(Decimal("0.05")) == Decimal("0.005")
    assert live_pool.slippage_collar(Decimal("0.30")) == Decimal("0.02")


def test_order_floors_entry_and_exit() -> None:
    cfg = {"live_allocator": "pool"}
    ok, reason = live_pool.check_order_floors(
        units=Decimal("0.0003"),
        price=Decimal("100000"),
        worst_price=Decimal("100500"),
        stop_price=Decimal("95000"),
        side="long",
        settings=cfg,
    )
    assert ok and reason is None

    # Below $12 entry floor
    ok_small, why_small = live_pool.check_order_floors(
        units=Decimal("0.0001"),
        price=Decimal("100000"),
        worst_price=Decimal("100500"),
        stop_price=Decimal("95000"),
        side="long",
        settings=cfg,
    )
    assert not ok_small and why_small and "below_minimum" in why_small

    # Wide 20% stop on a $12 entry leaves $9.60 at stop (< $10.20 exit floor)
    ok_wide, why_wide = live_pool.check_order_floors(
        units=Decimal("12"),
        price=Decimal("1"),
        worst_price=Decimal("1.02"),
        stop_price=Decimal("0.80"),
        side="long",
        settings=cfg,
    )
    assert not ok_wide and why_wide and "exit_below_minimum" in why_wide


def test_check_pool_limits_enforces_all_caps() -> None:
    cfg = {"live_allocator": "pool"}
    # Healthy entry on $1,000 account: $30 order, $1.65 adverse risk
    ok, _ = live_pool.check_pool_limits(
        asset="BTC",
        direction="long",
        add_risk_usd=Decimal("1.65"),
        add_notional_usd=Decimal("30"),
        equity_usd=Decimal("1000"),
        open_positions=[],
        daily_loss_used_usd=0,
        daily_loss_limit_usd=Decimal("30"),
        drawdown_used_usd=0,
        drawdown_limit_usd=Decimal("50"),
        settings=cfg,
    )
    assert ok

    # Exceeds 1% per-trade limit
    ok_trade, why_trade = live_pool.check_pool_limits(
        asset="BTC",
        direction="long",
        add_risk_usd=Decimal("10.01"),
        add_notional_usd=Decimal("200"),
        equity_usd=Decimal("1000"),
        open_positions=[],
        settings=cfg,
    )
    assert not ok_trade and "trade adverse risk" in why_trade

    # Exceeds 1.5% per-coin limit (no hedge credit for opposing short!)
    ok_coin, why_coin = live_pool.check_pool_limits(
        asset="DOGE",
        direction="short",
        add_risk_usd=Decimal("4.00"),
        add_notional_usd=Decimal("80"),
        equity_usd=Decimal("1000"),
        open_positions=[{"asset": "DOGE", "direction": "long", "notional_usd": 160, "risk_usd": 12.00}],
        settings=cfg,
    )
    assert not ok_coin and "per-coin limit" in why_coin

    # Exceeds 5.0% total normal stop risk limit
    ok_tot, why_tot = live_pool.check_pool_limits(
        asset="ETH",
        direction="long",
        add_risk_usd=Decimal("3.00"),
        add_notional_usd=Decimal("40"),
        equity_usd=Decimal("1000"),
        open_positions=[
            {"asset": coin, "direction": "long", "notional_usd": 75, "risk_usd": 12}
            for coin in ("BTC", "XRP", "SOL", "ADA")
        ],
        settings=cfg,
    )
    assert not ok_tot and "normal stop risk" in why_tot

    # Exceeds daily loss room (against normal stop risk, not emergency crash stress)
    ok_day, why_day = live_pool.check_pool_limits(
        asset="ETH",
        direction="long",
        add_risk_usd=Decimal("2.00"),
        add_notional_usd=Decimal("40"),
        equity_usd=Decimal("1000"),
        open_positions=[{"asset": "BTC", "direction": "long", "notional_usd": 60, "risk_usd": 4.00}],
        daily_loss_used_usd=Decimal("24.00"),
        daily_loss_limit_usd=Decimal("30.00"),
        settings=cfg,
    )
    assert not ok_day and "daily loss limit" in why_day

    # Exceeds drawdown room (against normal stop risk, not emergency crash stress)
    ok_dd, why_dd = live_pool.check_pool_limits(
        asset="ETH",
        direction="long",
        add_risk_usd=Decimal("2.00"),
        add_notional_usd=Decimal("40"),
        equity_usd=Decimal("1000"),
        open_positions=[{"asset": "BTC", "direction": "long", "notional_usd": 60, "risk_usd": 4.00}],
        drawdown_used_usd=Decimal("44.00"),
        drawdown_limit_usd=Decimal("50.00"),
        settings=cfg,
    )
    assert not ok_dd and "drawdown halt" in why_dd


def test_split_normal_and_emergency_budgets() -> None:
    cfg = {"live_allocator": "pool"}
    # 5 open positions totaling $15 normal stop risk and ~$400 notional (~$57 emergency crash stress).
    # Under the old coupled rule this was blocked because $57 > $25. With separated budgets:
    # normal ($17 + costs <= $25) AND emergency (~$65 <= $100) BOTH pass!
    open_pos = [
        {"asset": coin, "direction": "long", "notional_usd": 80, "risk_usd": 3.0}
        for coin in ("BTC", "ETH", "SOL", "DOGE", "ADA")
    ]
    ok, why = live_pool.check_pool_limits(
        asset="AVAX",
        direction="long",
        add_risk_usd=Decimal("2.00"),
        add_notional_usd=Decimal("60"),
        equity_usd=Decimal("1000"),
        open_positions=open_pos,
        daily_loss_used_usd=Decimal("0"),
        daily_loss_limit_usd=Decimal("30"),
        drawdown_used_usd=Decimal("5"),
        drawdown_limit_usd=Decimal("50"),
        settings=cfg,
    )
    assert ok, why
    assert "normal" in why and "emergency" in why

    # Independent 10% emergency crash ceiling still blocks huge tight-stop notional even when normal < 2.5%
    tight_high_notional = [
        {"asset": coin, "direction": "long", "notional_usd": 240, "risk_usd": 2.0}
        for coin in ("BTC", "ETH", "SOL", "DOGE")
    ]
    ok_em, why_em = live_pool.check_pool_limits(
        asset="AVAX",
        direction="long",
        add_risk_usd=Decimal("1.50"),
        add_notional_usd=Decimal("150"),
        equity_usd=Decimal("1000"),
        open_positions=tight_high_notional,
        settings=cfg,
    )
    assert not ok_em and "emergency crash exposure" in why_em, why_em

    # Independent 3.5% per-coin emergency ceiling blocks oversized single-coin crash stress
    ok_coin_em, why_coin_em = live_pool.check_pool_limits(
        asset="BTC",
        direction="long",
        add_risk_usd=Decimal("2.00"),
        add_notional_usd=Decimal("340"),
        equity_usd=Decimal("1000"),
        open_positions=[],
        settings=cfg,
    )
    assert not ok_coin_em and "per-coin emergency limit" in why_coin_em, why_coin_em

    # Pool snapshot exposes both separated budgets cleanly
    snap = live_pool.pool_snapshot(
        1000,
        {"available": True, "positions": open_pos, "total_risk_usd": 15.0},
        cfg,
    )
    assert snap["max_total_risk_pct"] == 5.0
    assert snap["max_coin_risk_pct"] == 1.5
    assert snap["max_emergency_risk_pct"] == 10.0
    assert snap["normal_risk_used_usd"] == pytest.approx(15.4, abs=0.1)
    assert snap["normal_room_usd"] == pytest.approx(34.6, abs=0.1)
    assert snap["emergency_risk_limit_usd"] == 100.0
    assert snap["emergency_risk_used_usd"] > 50.0
    assert snap["emergency_room_usd"] > 30.0
    assert snap["estimated_room_trades"] is not None and snap["estimated_room_trades"] >= 10


def test_pool_settings_endpoint_updates_and_validates() -> None:
    from fastapi import HTTPException
    from forven.db import init_db, kv_get, kv_set
    from forven.routers.live_netting import SharedPoolSettingsBody, update_shared_pool_settings

    init_db()
    old = kv_get("forven:settings", {}) or {}
    try:
        res = update_shared_pool_settings(
            SharedPoolSettingsBody(
                sizing_share_pct=20.0,
                max_total_risk_pct=5.0,
                max_coin_risk_pct=1.5,
                max_emergency_risk_pct=10.0,
                max_outage_coin_risk_pct=3.5,
            )
        )
        assert res["updated"]["live_pool_sizing_share_pct"] == 20.0
        assert res["updated"]["live_pool_max_total_risk_pct"] == 5.0
        assert res["updated"]["live_pool_max_coin_risk_pct"] == 1.5
        assert res["updated"]["live_pool_max_emergency_risk_pct"] == 10.0
        assert res["updated"]["live_pool_max_outage_coin_risk_pct"] == 3.5
        saved = kv_get("forven:settings", {}) or {}
        assert saved["live_pool_sizing_share_pct"] == 20.0

        with pytest.raises(HTTPException) as exc_info:
            update_shared_pool_settings(SharedPoolSettingsBody(sizing_share_pct=75.0))
        assert exc_info.value.status_code == 400
    finally:
        kv_set("forven:settings", old)


def test_entry_sort_key_exits_first_and_rotates_by_bar() -> None:
    rows = [
        {"strategy_id": "S1", "signal": {"bar_time": "2026-12-24T12:00:00Z"}},
        {"strategy_id": "S2", "signal": {"bar_time": "2026-12-24T12:00:00Z"}},
        {"strategy_id": "S3", "signal": {"bar_time": "2026-12-24T12:00:00Z"}},
        {"strategy_id": "S4", "signal": {"bar_time": "2026-12-24T12:00:00Z"}},
    ]
    ordered = sorted(rows, key=lambda r: live_pool.entry_sort_key(r, {"S3"}))
    assert ordered[0]["strategy_id"] == "S3"
    # Deterministic regardless of input order
    ordered_rev = sorted(reversed(rows), key=lambda r: live_pool.entry_sort_key(r, {"S3"}))
    assert [r["strategy_id"] for r in ordered] == [r["strategy_id"] for r in ordered_rev]


def test_disaster_level_protects_carry_without_strategy_rows() -> None:
    # No strategy rows on the long side, but net_units > 0 from carry: must still produce a stop!
    level = live_netting.disaster_level([], net_units=0.1, gap_pct=0.5, carry_mark=100.0)
    assert level is not None
    direction, price = level
    assert direction == "long"
    assert price == pytest.approx(100.0 * (1.0 - live_netting.NO_STOP_FALLBACK_FRAC) * 0.995)


def test_live_equity_slice_and_probation_in_pool_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    from forven.db import get_db, init_db, kv_get, kv_set
    from forven.exchange import risk
    from forven import probation

    init_db()
    old = kv_get("forven:settings", {}) or {}
    kv_set("forven:settings", {**old, "live_allocator": "pool"})
    monkeypatch.setattr(risk, "_live_netting_on", lambda: True)
    monkeypatch.setattr(risk, "live_cohort_ids", lambda: ["S1", "S2"])
    with get_db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO strategies (id, name, symbol, timeframe, stage, status, params) "
            "VALUES ('S_POOL_TEST', 'Pool Test', 'BTC/USDT', '1h', 'live_graduated', 'live_graduated', '{}')"
        )
        conn.execute(
            "INSERT OR REPLACE INTO strategy_probation (strategy_id, state, size_pct, entered_at) "
            "VALUES ('S_POOL_TEST', 'active', 25.0, '2026-12-01T00:00:00+00:00')"
        )
    try:
        slice_usd, meta = risk.live_equity_slice(1004.40)
        assert slice_usd == pytest.approx(200.88, abs=0.01)
        assert meta["allocator"] == "pool"

        # Legacy stage alone does not prove membership in the adopted roster
        block, scale, pmeta = probation.entry_permission("S_POOL_TEST")
        assert block is not None
        assert scale == 0.0
        assert pmeta is None

        # Paused strategy remains blocked in pool mode
        with get_db() as conn:
            conn.execute("UPDATE strategy_probation SET state='paused' WHERE strategy_id='S_POOL_TEST'")
        block_paused, scale_paused, _ = probation.entry_permission("S_POOL_TEST")
        assert block_paused is not None
        assert scale_paused == 0.0

        snap = live_pool.pool_snapshot(1004.40, {"available": True, "total_risk_usd": 0.0})
        assert snap["active"] is True
        assert snap["sizing_basis_usd"] == 200.88
        assert snap["total_risk_limit_usd"] == 50.22
    finally:
        kv_set("forven:settings", old)


def test_generation_ignores_routine_daemon_ticks_but_catches_real_changes() -> None:
    from forven.db import get_db, init_db, kv_set
    from forven.portfolio.guards import generation

    init_db()
    kv_set(
        "risk_state",
        {
            "high_water_mark": 1026.95,
            "kill_switch_active": False,
            "daily_loss_halt": False,
            "drawdown_pct": 0.0218,
            "last_equity": 1004.40,
            "updated_at": "2026-12-24T17:51:45+00:00",
        },
    )
    kv_set(
        "daily_risk",
        {
            "date": "2026-12-24",
            "start_equity": 1004.60,
            "current_equity": 1004.40,
            "pnl_pct": -0.0002,
            "updated_at": "2026-12-24T17:51:45+00:00",
        },
    )
    kv_set(
        "forven:live_netting:last_sweep",
        {
            "at": "2026-12-24T17:51:40+00:00",
            "started_ns": 100,
            "positions": {"AVAX": -4.15},
            "resting_stops": {"AVAX": "642484328961"},
            "mismatched": [],
        },
    )
    kv_set(
        "daemon_state",
        {
            "exchange_account": {
                "accountValue": 1004.40,
                "totalMarginUsed": 25.07,
                "withdrawable": 979.33,
                "source": "exchange",
                "network": "mainnet",
                "degraded": False,
                "books": {},
                "synced_at": "2026-12-24T17:51:45+00:00",
                "exposure_verified": True,
                "account_scope": "abc",
            },
            "recovery_active": False,
            "recovery_status": "ok",
            "recovery_discrepancy_count": 0,
            "last_reconcile_status": "ok",
            "last_reconcile": "2026-12-24T17:50:00+00:00",
            "reconciliation_issues": 0,
        },
    )
    with get_db() as conn:
        g0 = generation(conn, "S21932")

    # Routine 15-second daemon tick: timestamps & live mark-to-market move
    kv_set(
        "risk_state",
        {
            "high_water_mark": 1026.95,
            "kill_switch_active": False,
            "daily_loss_halt": False,
            "drawdown_pct": 0.0217,
            "last_equity": 1004.47,
            "updated_at": "2026-12-24T17:51:52+00:00",
        },
    )
    kv_set(
        "daily_risk",
        {
            "date": "2026-12-24",
            "start_equity": 1004.60,
            "current_equity": 1004.47,
            "pnl_pct": -0.00013,
            "updated_at": "2026-12-24T17:51:52+00:00",
        },
    )
    kv_set(
        "forven:live_netting:last_sweep",
        {
            "at": "2026-12-24T17:51:52+00:00",
            "started_ns": 200,
            "positions": {"AVAX": -4.15},
            "resting_stops": {"AVAX": "642484328961"},
            "mismatched": [],
        },
    )
    kv_set(
        "daemon_state",
        {
            "exchange_account": {
                "accountValue": 1004.47,
                "totalMarginUsed": 25.09,
                "withdrawable": 979.38,
                "source": "exchange",
                "network": "mainnet",
                "degraded": False,
                "books": {},
                "synced_at": "2026-12-24T17:51:52+00:00",
                "exposure_verified": True,
                "account_scope": "abc",
            },
            "recovery_active": False,
            "recovery_status": "ok",
            "recovery_discrepancy_count": 0,
            "last_reconcile_status": "ok",
            "last_reconcile": "2026-12-24T17:51:52+00:00",
            "reconciliation_issues": 0,
        },
    )
    with get_db() as conn:
        g1 = generation(conn, "S21932")
    assert g1 == g0

    # Real safety changes MUST still change generation
    kv_set(
        "risk_state",
        {
            "high_water_mark": 1026.95,
            "kill_switch_active": True,
            "daily_loss_halt": False,
            "updated_at": "2026-12-24T17:51:53+00:00",
        },
    )
    with get_db() as conn:
        g2 = generation(conn, "S21932")
    assert g2 != g0

    # Restore risk_state, verify a netting mismatch changes generation
    kv_set(
        "risk_state",
        {
            "high_water_mark": 1026.95,
            "kill_switch_active": False,
            "daily_loss_halt": False,
            "updated_at": "2026-12-24T17:51:54+00:00",
        },
    )
    kv_set(
        "forven:live_netting:last_sweep",
        {
            "at": "2026-12-24T17:51:54+00:00",
            "started_ns": 300,
            "positions": {"AVAX": -4.15},
            "resting_stops": {"AVAX": "642484328961"},
            "mismatched": ["BTC"],
        },
    )
    with get_db() as conn:
        g3 = generation(conn, "S21932")
    assert g3 != g0


def test_after_fill_triggers_immediate_sweep_in_pool_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    from forven.db import init_db, kv_get, kv_set

    init_db()
    old = kv_get("forven:settings", {}) or {}
    kv_set("forven:settings", {**old, "live_allocator": "pool"})
    calls: list[tuple[str, object]] = []
    monkeypatch.setattr(live_netting, "enabled", lambda: True)
    monkeypatch.setattr(
        live_netting,
        "refresh_disaster_stop",
        lambda coin, testnet=None: calls.append(("stop", coin)) or "placed",
    )
    monkeypatch.setattr(
        live_netting,
        "sweep",
        lambda testnet=None: calls.append(("sweep", testnet)) or {},
    )
    try:
        live_netting.after_fill("ETH", testnet=False)
        assert calls == [("stop", "ETH"), ("sweep", False)]
    finally:
        kv_set("forven:settings", old)


def test_after_fill_retries_sweep_when_new_stop_not_yet_visible(monkeypatch: pytest.MonkeyPatch) -> None:
    from forven.db import init_db, kv_get, kv_set

    init_db()
    old = kv_get("forven:settings", {}) or {}
    kv_set("forven:settings", {**old, "live_allocator": "pool"})
    sweep_attempts = 0
    sleeps: list[float] = []

    monkeypatch.setattr(live_netting, "enabled", lambda: True)
    monkeypatch.setattr(live_netting, "refresh_disaster_stop", lambda coin, testnet=None: "placed")
    monkeypatch.setattr(live_netting, "_tracked_stops", lambda: {"ADA": {"oid": "999001"}})
    monkeypatch.setattr(live_netting.time, "sleep", lambda s: sleeps.append(s))

    def fake_sweep(testnet=None):
        nonlocal sweep_attempts
        sweep_attempts += 1
        # Attempt 1 simulates Hyperliquid propagation lag (new OID absent); attempt 2 sees it!
        resting = {} if sweep_attempts == 1 else {"ADA": "999001"}
        kv_set(live_netting.SWEEP_KV_KEY, {"resting_stops": resting})
        return {}

    monkeypatch.setattr(live_netting, "sweep", fake_sweep)
    try:
        live_netting.after_fill("ADA", testnet=False)
        assert sweep_attempts == 2
        assert len(sleeps) == 1
    finally:
        kv_set("forven:settings", old)


def test_parallel_candle_cache_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    from forven import daemon

    published: list[str] = []
    monkeypatch.setattr(daemon, "_active_coins", lambda: ["BTC", "ETH", "SOL"])
    monkeypatch.setattr(daemon, "fetch_market_candles", lambda coin, bars=360, interval="1h": [{"c": 1.0}])
    monkeypatch.setattr(daemon, "dataframe_to_ohlcv_rows", lambda df, max_rows=360: [{"c": 1.0}])
    monkeypatch.setattr(
        daemon,
        "publish_candle_snapshot",
        lambda coin, rows, src, interval="1h", max_rows=360: published.append(coin) or True,
    )
    monkeypatch.setattr(daemon, "_persist_daemon_state", lambda st: None)

    state: dict = {}
    asyncio.run(daemon._refresh_candle_cache(state))
    assert sorted(published) == ["BTC", "ETH", "SOL"]
    assert state["candle_cache_assets"] == ["BTC", "ETH", "SOL"]


def test_live_only_scan_filters_out_paper_strategies(monkeypatch: pytest.MonkeyPatch) -> None:
    from forven import scanner

    evaluated: list[list[str]] = []
    monkeypatch.setattr(scanner, "ensure_db_initialized", lambda: None)
    monkeypatch.setattr(scanner, "_scanner_execution_enabled", lambda: True)
    monkeypatch.setattr(scanner, "sync_from_trades", lambda: None)
    monkeypatch.setattr(scanner, "_load_live_price_cache", lambda: ({}, 0.0))
    monkeypatch.setattr(scanner, "_open_position_strategy_ids", lambda: set())
    monkeypatch.setattr(
        scanner,
        "_load_deployed_strategies",
        lambda: {
            "S_LIVE": {"asset": "BTC", "stage": "live_graduated", "status": "live_graduated"},
            "S_PAPER": {"asset": "XRP", "stage": "paper", "status": "paper"},
        },
    )

    def fake_eval(strats, *args, **kwargs):
        evaluated.append(sorted(strats.keys()))
        return {}, []

    monkeypatch.setattr(scanner, "_evaluate_signal_matrix", fake_eval)
    monkeypatch.setattr(scanner, "_apply_execution_actions", lambda rows, diag: [])
    res = scanner.run_scan(execute_positions=True, live_only=True)
    assert res["mode"] == "live_only"
    assert evaluated == [["S_LIVE"]]


def test_edge_ranked_entry_priority_orders_highest_quality_first() -> None:
    rows = [
        {"strategy_id": "S_LOW", "signal": {"bar_time": "2026-12-26T12:00:00Z"}},
        {"strategy_id": "S_HIGH", "signal": {"bar_time": "2026-12-26T12:00:00Z"}},
        {"strategy_id": "S_MID", "signal": {"bar_time": "2026-12-26T12:00:00Z"}},
        {"strategy_id": "S_EXIT", "signal": {"bar_time": "2026-12-26T12:00:00Z"}},
    ]
    scores = {"S_LOW": -0.5, "S_MID": 1.1, "S_HIGH": 2.8, "S_EXIT": -1.0}
    ordered = sorted(rows, key=lambda r: live_pool.entry_sort_key(r, {"S_EXIT"}, quality_scores=scores))
    # Exits ALWAYS first, then highest verified quality score first
    assert [r["strategy_id"] for r in ordered] == ["S_EXIT", "S_HIGH", "S_MID", "S_LOW"]


def test_adverse_funding_gate_blocks_extreme_bleed_and_fails_open() -> None:
    cfg = {"live_allocator": "pool", "live_pool_max_adverse_funding_bps": 2.0}
    # Long paying +2.5 bps/hr (> 2.0 bps/hr) -> blocked
    ok_bad, why_bad = live_pool.check_adverse_funding("BTC", "long", funding_rate=0.00025, settings=cfg)
    assert not ok_bad and why_bad and "adverse_funding" in why_bad

    # Short RECEIVING +2.5 bps/hr -> allowed!
    ok_good, _ = live_pool.check_adverse_funding("BTC", "short", funding_rate=0.00025, settings=cfg)
    assert ok_good

    # Short PAYING -2.5 bps/hr -> blocked!
    ok_short_bad, _ = live_pool.check_adverse_funding("BTC", "short", funding_rate=-0.00025, settings=cfg)
    assert not ok_short_bad

    # Normal +0.5 bps/hr -> allowed
    ok_norm, _ = live_pool.check_adverse_funding("BTC", "long", funding_rate=0.00005, settings=cfg)
    assert ok_norm

    # Cap 0 disables gate; missing telemetry fails open
    ok_disabled, _ = live_pool.check_adverse_funding(
        "BTC", "long", funding_rate=0.001, settings={"live_allocator": "pool", "live_pool_max_adverse_funding_bps": 0.0}
    )
    assert ok_disabled
    ok_missing, _ = live_pool.check_adverse_funding("BTC", "long", funding_rate=float("nan"), settings=cfg)
    assert ok_missing


def test_hyperliquid_bootstrap_cache_ttl_and_funding_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    from forven.exchange import hyperliquid as hl
    from forven import market_data as md

    # Verify funding rates cache hits metaAndAssetCtxs once across multiple coin lookups
    calls = 0

    def fake_post(payload):
        nonlocal calls
        calls += 1
        return [
            {"universe": [{"name": "BTC"}, {"name": "ETH"}]},
            [{"funding": "0.00012"}, {"funding": "-0.00008"}],
        ]

    monkeypatch.setattr(md, "post_hyperliquid_info", fake_post)
    monkeypatch.setattr(md, "_FUNDING_CACHE", (0.0, {}))
    assert md.fetch_hyperliquid_funding_rate("BTC") == pytest.approx(0.00012)
    assert md.fetch_hyperliquid_funding_rate("ETH") == pytest.approx(-0.00008)
    assert calls == 1

    # Verify _EXCHANGE_BOOTSTRAP_CACHE reuses cached metadata within TTL
    url = "https://cache-test.hyperliquid.local"
    hl._EXCHANGE_BOOTSTRAP_CACHE.pop(url, None)
    meta_calls = 0

    class _FakeDirect:
        def _post(self, body):
            nonlocal meta_calls
            meta_calls += 1
            return {"universe": [{"name": "BTC", "szDecimals": 5}]}

        def spot_meta(self):
            return {"tokens": [], "universe": []}

    monkeypatch.setattr(hl, "_get_direct_info_client", lambda u: _FakeDirect())
    b1 = hl._build_exchange_sdk_bootstrap(url)
    b2 = hl._build_exchange_sdk_bootstrap(url)
    assert meta_calls == 1 and b1["meta"] == b2["meta"]
    hl._EXCHANGE_BOOTSTRAP_CACHE.pop(url, None)


def test_entry_event_already_claimed_does_not_trip_failed_open_breaker() -> None:
    from datetime import datetime, timezone
    from forven.db import get_db, init_db
    from forven.exchange import risk

    init_db()
    now_iso = datetime.now(timezone.utc).isoformat()
    with get_db() as conn:
        conn.execute("DELETE FROM trades WHERE id IN ('T_CLAIM_1', 'T_CLAIM_2', 'T_CLAIM_3')")
        for tid in ("T_CLAIM_1", "T_CLAIM_2", "T_CLAIM_3"):
            conn.execute(
                """INSERT INTO trades
                   (id, strategy, strategy_id, asset, direction, status, execution_type,
                    entry_price, size, opened_at, closed_at, failure_reason)
                   VALUES (?, 'S_CLAIM_TEST', 'S_CLAIM_TEST', 'BTC', 'long', 'FAILED', 'live',
                           50000, 0.001, ?, ?, 'refusing to open: entry_event_already_claimed')""",
                (tid, now_iso, now_iso),
            )
    blocked, reason = risk._is_strategy_in_failed_open_cooldown(
        "S_CLAIM_TEST",
        "BTC",
        "long",
        {"live_failed_open_cooldown_minutes": 15, "live_failed_open_max_attempts": 3, "live_failed_open_window_hours": 6},
    )
    assert blocked is False and reason is None

    # Transient pre-submission book_changed races must also never trip the 6h breaker
    with get_db() as conn:
        conn.execute("DELETE FROM trades WHERE id IN ('T_BOOK_1', 'T_BOOK_2', 'T_BOOK_3')")
        for tid in ("T_BOOK_1", "T_BOOK_2", "T_BOOK_3"):
            conn.execute(
                """INSERT INTO trades
                   (id, strategy, strategy_id, asset, direction, status, execution_type,
                    entry_price, size, opened_at, closed_at, failure_reason)
                   VALUES (?, 'S_BOOK_TEST', 'S_BOOK_TEST', 'BTC', 'long', 'FAILED', 'live',
                           50000, 0.001, ?, ?, 'refusing to open T_BOOK: book_changed')""",
                (tid, now_iso, now_iso),
            )
    blocked_b, reason_b = risk._is_strategy_in_failed_open_cooldown(
        "S_BOOK_TEST",
        "BTC",
        "long",
        {"live_failed_open_cooldown_minutes": 15, "live_failed_open_max_attempts": 3, "live_failed_open_window_hours": 6},
    )
    assert blocked_b is False and reason_b is None
