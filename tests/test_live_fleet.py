"""Live fleet scorecard behind the dashboard: states, entry blocks, net P&L, fills."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from forven.api_domains.live_fleet import build_live_fleet, count_live_armed
from forven.db import get_db

NOW = datetime(2026, 9, 25, 12, 0, tzinfo=timezone.utc)
SCANNER_TS = "%Y-%m-%dT%H:%M:%S+00:00"


@pytest.mark.parametrize("detail", [
    "cannot verify pool sizing and open inventory",
    "pool sizing changed before submission",
    "Pool sizing, exposure or account changed. Re-evaluate before entry.",
    "24h volume unavailable. Check public market data and retry.",
])
def test_pool_sizing_episode_expires_but_is_retained_in_history(detail: str) -> None:
    from forven.api_domains.live_fleet import _blocked_entries

    reason = f"BLOCKED XRP live — {detail}"
    row = {"ts": _ago(hours=7).isoformat(), "incumbent_size": False, "block_reason": reason}
    old = _blocked_entries([row], NOW, timedelta(hours=6), pool=True)
    assert old["in_force_at"] is None and old["last_reason"] == reason and old["count"] == 1
    assert _blocked_entries([row], NOW, timedelta(hours=8), pool=True)["in_force_at"] == row["ts"]
    assert _blocked_entries([row], NOW, pool=False)["in_force_at"] == row["ts"]


def test_dashboard_requires_later_verified_reconciliation(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.db import kv_set
    from tests.portfolio_fixtures import verified_mainnet

    monkeypatch.setattr("forven.daemon.account_scope", lambda testnet: "verified")
    kv_set("forven:settings", {"live_allocator": "pool"})
    _strategy("S1")
    _scan("S1", _ago(minutes=1))
    outage = "BLOCKED BTC live — Startup exchange recovery active — DNS failure"
    pending = "BLOCKED BTC live — Portfolio budget unavailable: reconciliation_pending. Reconcile first."
    cooldown = "BLOCKED BTC live — Failed-open cooldown for S1: Wait 0.4m before retrying."
    _blocked_entry("S1", _ago(hours=10), pending)
    _blocked_entry("S1", _ago(hours=9), outage)
    _blocked_entry("S1", _ago(hours=8), cooldown)

    def score(**changes: object) -> dict:
        state = verified_mainnet(_ago(minutes=2).timestamp())
        kv_set("daemon_state", {**state, **changes})
        return _by_id(build_live_fleet(now=NOW))["S1"]

    for fault in (
        {"recovery_active": True}, {"recovery_requires_operator": True},
        {"last_reconcile_scope": "other"}, {"reconciliation_issues": 1},
        {"last_reconcile": _ago(minutes=30).isoformat()},
    ):
        row = score(**fault)
        assert row["state"] == "blocked"
        assert row["blocked_entries"]["in_force_reason"] == outage
        assert row["blocked_entries"]["last_reason"] == cooldown
    row = score()
    assert row["state"] == "watching"
    assert row["blocked_entries"]["count"] == 3
    assert row["blocked_entries"]["in_force_reason"] is None
    _blocked_entry("S1", _ago(minutes=1), pending)
    assert score()["blocked_entries"]["in_force_reason"] == pending


def _ago(**delta: float) -> datetime:
    return NOW - timedelta(**delta)


def _strategy(sid: str, stage: str = "live_graduated", live_since: datetime | None = None) -> None:
    with get_db() as conn:
        conn.execute(
            "INSERT INTO strategies (id, name, symbol, timeframe, stage, status, stage_changed_at) "
            "VALUES (?, ?, 'BTC/USDT', '1h', ?, ?, ?)",
            (sid, f"name-{sid}", stage, stage, (live_since or _ago(days=60)).isoformat()),
        )


def _trade(
    tid: str,
    sid: str,
    *,
    status: str = "CLOSED",
    execution_type: str = "live",
    pnl_usd: float | None = None,
    net_pnl_pct: float | None = None,
    opened: datetime | None = None,
    closed: datetime | None = None,
    failure_reason: str | None = None,
    signal_data: str | None = None,
) -> None:
    opened = opened or _ago(days=2)
    if status == "CLOSED" and closed is None:
        closed = opened + timedelta(hours=1)
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO trades
            (id, strategy, strategy_id, asset, direction, entry_price, fill_entry_price, size,
             leverage, status, execution_type, pnl_usd, net_pnl_pct, opened_at, closed_at,
             failure_reason, signal_data)
            VALUES (?, ?, ?, 'BTC', 'long', 100, 100, 1, 2, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                tid, sid, sid, status, execution_type, pnl_usd, net_pnl_pct,
                opened.isoformat(), closed.isoformat() if closed else None,
                failure_reason, signal_data,
            ),
        )


def _scan(
    sid: str,
    at: datetime,
    *,
    signal_type: str = "evaluate",
    matched: bool = False,
    executed: bool = False,
    reason: str | None = "no_signal",
) -> None:
    with get_db() as conn:
        conn.execute(
            "INSERT INTO scanner_signal_results "
            "(ts, strategy_id, symbol, signal_type, matched, executed, block_reason) "
            "VALUES (?, ?, 'BTC', ?, ?, ?, ?)",
            (at.strftime(SCANNER_TS), sid, signal_type, int(matched), int(executed), reason),
        )


def _blocked_entry(sid: str, at: datetime, reason: str) -> None:
    _scan(sid, at, signal_type="entry", matched=True, reason=reason)


def _by_id(payload: dict) -> dict[str, dict]:
    return {row["strategy_id"]: row for row in payload["strategies"]}


@pytest.mark.usefixtures("forven_db")
def test_paper_fleet_uses_verified_same_candle_wait_without_rewriting_evaluation() -> None:
    from forven.api_domains.live_fleet import build_paper_fleet
    from forven.db import kv_set
    from forven.execution_observations import SAME_BAR_WAIT

    evaluated = NOW + timedelta(minutes=2)
    checked = NOW + timedelta(minutes=46)
    now = NOW + timedelta(minutes=49)
    names = ("flat", "prior_hold", "open", "live", "no_check", "older_bar", "error", "legacy")
    for sid in names:
        _strategy(sid, stage="live_graduated" if sid == "live" else "paper")
        if sid != "no_check":
            _scan(sid, _ago(minutes=5) if sid == "older_bar" else evaluated)
    _blocked_entry("prior_hold", _ago(minutes=10), "insufficient balance")
    _trade("P1", "open", status="OPEN", execution_type="paper", opened=NOW)
    diagnostics = {
        sid: {"strategy_id": sid, "execution_decision": "skipped", "skip_reason": SAME_BAR_WAIT}
        for sid in names
    }
    diagnostics["legacy"] = {"execution_decision": "skipped", "blocked_reason": SAME_BAR_WAIT}
    diagnostics["error"]["blocked_reason"] = "data unavailable"
    kv_set("scanner_state", {
        "mode": "signal_execution", "execution_allowed": True,
        "last_scan": checked.isoformat(), "last_execution_scan": checked.isoformat(),
        "diagnostics": diagnostics,
    })
    rows = _by_id(build_paper_fleet(now=now))
    for sid in ("flat", "legacy", "prior_hold"):
        assert rows[sid]["state"] == ("blocked" if sid == "prior_hold" else "watching")
        assert rows[sid]["last_scan"]["at"] == evaluated.isoformat()
        assert rows[sid]["last_scan"]["same_bar_wait_checked_at"] == checked.isoformat()
    for sid in ("open", "no_check", "older_bar", "error"):
        assert rows[sid]["state"] == "stale"
        assert "same_bar_wait_checked_at" not in (rows[sid]["last_scan"] or {})
    assert _by_id(build_live_fleet(now=now))["live"]["state"] == "stale"


@pytest.mark.usefixtures("forven_db")
@pytest.mark.parametrize("change", [
    {"last_scan": "invalid"},
    {"last_scan": "2026-09-25T12:51:00+00:00", "last_execution_scan": "2026-09-25T12:51:00+00:00"},
    {"last_scan": "2026-09-25T12:10:00+00:00", "last_execution_scan": "2026-09-25T12:10:00+00:00"},
    {"last_execution_scan": None}, {"execution_allowed": False},
    {"mode": "signal_only"}, {"diagnostics": []}, {"diagnostics": {"P1": None}},
])
def test_paper_fleet_never_asserts_freshness_from_unverified_wait(change: dict) -> None:
    from forven.api_domains.live_fleet import build_paper_fleet
    from forven.db import kv_set
    from forven.execution_observations import SAME_BAR_WAIT

    _strategy("P1", stage="paper")
    _scan("P1", NOW)
    checked = (NOW + timedelta(minutes=46)).isoformat()
    kv_set("scanner_state", {
        "mode": "signal_execution", "execution_allowed": True,
        "last_scan": checked, "last_execution_scan": checked,
        "diagnostics": {"P1": {"execution_decision": "skipped", "skip_reason": SAME_BAR_WAIT}},
        **change,
    })
    row = _by_id(build_paper_fleet(now=NOW + timedelta(minutes=49)))["P1"]
    assert row["state"] == "stale"
    assert "same_bar_wait_checked_at" not in row["last_scan"]


def test_states_follow_positions_blocks_and_scans(forven_db):
    for sid in ("S1", "S2", "S3", "S4", "S5"):
        _strategy(sid)
    _strategy("P1", stage="paper")
    for sid in ("S1", "S2", "S3", "S4", "P1"):
        _scan(sid, _ago(minutes=2))

    _trade("E1", "S1", status="OPEN", opened=_ago(hours=3))
    _blocked_entry("S2", _ago(days=1), "BLOCKED BTC live — book budget: holds $272; adding $332")
    _blocked_entry("S3", _ago(days=10), "BLOCKED BTC live — book budget: holds $100; adding $90")
    _blocked_entry("S4", _ago(days=2), "could not resolve strategy instance")
    _trade("E4", "S4", opened=_ago(days=1))
    _blocked_entry("P1", _ago(hours=1), "BLOCKED paper")

    rows = _by_id(build_live_fleet(now=NOW))

    assert set(rows) == {"S1", "S2", "S3", "S4", "S5"}
    assert rows["S1"]["state"] == "in_position"
    assert rows["S1"]["open_trade_ids"] == ["E1"]
    assert rows["S2"]["state"] == "blocked"
    assert rows["S3"]["state"] == "watching"  # its block is older than a week
    assert rows["S4"]["state"] == "watching"  # a later live entry filled
    assert rows["S5"]["state"] == "stale"  # never evaluated since going live


def test_open_position_without_fresh_scans_is_stale(forven_db):
    _strategy("S1")
    _scan("S1", _ago(hours=1))
    _trade("E1", "S1", status="OPEN")

    assert _by_id(build_live_fleet(now=NOW))["S1"]["state"] == "stale"


def test_blocked_entries_skip_placeholders_and_group_by_reason(forven_db):
    _strategy("S1")
    _scan("S1", _ago(minutes=1))
    for hours, held in ((30, 272), (20, 310), (10, 150)):
        _blocked_entry("S1", _ago(hours=hours), f"BLOCKED BTC live — wallet holds ${held}; adding $332")
    _blocked_entry("S1", _ago(hours=5), "validated leverage 1.3 cannot be applied")
    for reason in ("evaluation_only", "no_actionable_position_or_order", None, ""):
        _blocked_entry("S1", _ago(hours=1), reason)
    _scan("S1", _ago(hours=2), signal_type="exit", matched=True, reason="BLOCKED exit")
    _blocked_entry("S1", _ago(days=40), "BLOCKED outside the window")

    blocked = _by_id(build_live_fleet(now=NOW))["S1"]["blocked_entries"]

    assert blocked["count"] == 4
    assert blocked["last_reason"] == "validated leverage 1.3 cannot be applied"
    assert blocked["top_count"] == 3
    assert blocked["top_reason"] == "BLOCKED BTC live — wallet holds $150; adding $332"


def test_block_window_starts_at_go_live(forven_db):
    _strategy("S1", live_since=_ago(days=3))
    _scan("S1", _ago(minutes=1))
    _blocked_entry("S1", _ago(days=5), "BLOCKED while still in paper")
    _blocked_entry("S1", _ago(days=1), "BLOCKED live")

    assert _by_id(build_live_fleet(now=NOW))["S1"]["blocked_entries"]["count"] == 1


def test_mainnet_guard_refusals_stop_blocking_once_armed(forven_db, monkeypatch):
    _strategy("S1")
    _scan("S1", _ago(minutes=1))
    _blocked_entry(
        "S1", _ago(days=2),
        "LIVE-KERNEL-OPEN BTC FAILED \u2014 Refusing to place a MAINNET order: resolved "
        "testnet=False but FORVEN_ALLOW_MAINNET is not set.",
    )

    monkeypatch.delenv("FORVEN_ALLOW_MAINNET", raising=False)
    assert _by_id(build_live_fleet(now=NOW))["S1"]["state"] == "blocked"

    monkeypatch.setenv("FORVEN_ALLOW_MAINNET", "1")
    row = _by_id(build_live_fleet(now=NOW))["S1"]
    assert row["state"] == "watching"
    assert row["blocked_entries"]["count"] == 0


def test_failed_open_brake_stops_blocking_once_its_window_drains(forven_db):
    """S21852: three failed ZEC opens tripped the 6h failed-open breaker on Nov 25;
    the strategy then stayed BLOCKED for a week although retries were allowed again."""
    _strategy("S1")
    _strategy("S2")
    _scan("S1", _ago(minutes=1))
    _scan("S2", _ago(minutes=1))
    failed = "LIVE-KERNEL-OPEN ZEC FAILED \u2014 Order must have minimum value of $10."
    breaker = (
        "BLOCKED ZEC live \u2014 Failed-open breaker for S1: 3 failed live opens on ZEC short "
        "in the last 6h (limit 3). Standing down until the window drains."
    )
    _blocked_entry("S1", _ago(hours=22), failed)
    _blocked_entry("S1", _ago(hours=19), breaker)
    _blocked_entry("S2", _ago(hours=3), breaker)

    rows = _by_id(build_live_fleet(now=NOW))
    assert rows["S1"]["state"] == "watching"
    assert rows["S1"]["blocked_entries"]["count"] == 2  # history kept for the Why tab
    assert rows["S2"]["state"] == "blocked"  # still inside the window


def test_refusing_a_coin_the_strategy_already_holds_is_not_a_block(forven_db):
    """A strategy that keeps signalling entry while in its own trade is in the trade
    it asked for; the paper desk listed these as "48 entries refused in 30 days"."""
    _strategy("S1")
    _scan("S1", _ago(minutes=1))
    _blocked_entry("S1", _ago(days=2), "BLOCKED XLM paper open — Strategy S1 already has an open XLM position.")

    row = _by_id(build_live_fleet(now=NOW))["S1"]
    assert row["state"] == "watching"
    assert row["blocked_entries"]["count"] == 0


def test_stats_realized_and_fills_use_net_live_pnl(forven_db):
    _strategy("S1")
    _scan("S1", _ago(minutes=1))
    # Gross $10 on $50 margin (100 x 1 / 2x) with an 8% net margin return = $4 net.
    _trade("E1", "S1", pnl_usd=10.0, net_pnl_pct=0.08, opened=_ago(days=3),
           signal_data='{"close_reason": "signal"}')
    _trade("E2", "S1", pnl_usd=-5.0, net_pnl_pct=-0.12, opened=_ago(days=20))
    _trade("E3", "S1", status="FAILED", opened=_ago(hours=5), failure_reason="rejected")
    _trade("P1", "S1", execution_type="paper", pnl_usd=500.0, opened=_ago(days=1))

    payload = build_live_fleet(now=NOW)
    trades = _by_id(payload)["S1"]["trades"]

    assert trades["closed"] == 2
    assert trades["wins"] == 1 and trades["losses"] == 1 and trades["failed"] == 1
    assert trades["net_pnl_usd"] == -2.0  # 4.00 - 6.00
    assert payload["realized"]["7d"]["net_pnl_usd"] == 4.0
    assert payload["realized"]["7d"]["closed"] == 1
    assert payload["realized"]["30d"]["net_pnl_usd"] == -2.0
    assert payload["realized"]["30d"]["profit_factor"] == 4.0 / 6.0

    fills = payload["recent_fills"]
    assert [fill["id"] for fill in fills] == ["E3", "E1", "E2"]
    assert fills[0]["status"] == "FAILED" and fills[0]["failure_reason"] == "rejected"
    assert fills[1]["net_pnl_usd"] == 4.0 and fills[1]["close_reason"] == "signal"


def test_stale_threshold_follows_scanner_interval(forven_db):
    _strategy("S1")
    _strategy("S2")
    _scan("S1", _ago(minutes=50))
    _scan("S2", _ago(minutes=70))
    with get_db() as conn:
        conn.execute("DELETE FROM scheduler_jobs WHERE id = 'forven-scanner-signal'")
        conn.execute(
            "INSERT INTO scheduler_jobs (id, name, schedule_type, schedule_expr, command) "
            "VALUES ('forven-scanner-signal', 'Live Scanner Signal Worker', 'interval', '600000', 'scan')"
        )

    payload = build_live_fleet(now=NOW)

    assert payload["stale_after_seconds"] == 3600  # six 10-minute scan intervals
    assert _by_id(payload)["S1"]["state"] == "watching"
    assert _by_id(payload)["S2"]["state"] == "stale"


def test_normal_scan_gaps_are_not_stale(forven_db):
    _strategy("S1")
    _scan("S1", _ago(minutes=16))
    _trade("E1", "S1", status="OPEN")

    payload = build_live_fleet(now=NOW)

    assert payload["stale_after_seconds"] == 1800
    assert _by_id(payload)["S1"]["state"] == "in_position"


def test_count_live_armed_counts_live_stage_and_live_bots(forven_db):
    _strategy("S1")
    _strategy("P1", stage="paper")
    with get_db() as conn:
        conn.execute("INSERT INTO bot_configs (id, name, model, execution_mode) VALUES ('b1', 'bot', 'm', 'live')")
        conn.execute("INSERT INTO bot_configs (id, name, model) VALUES ('b2', 'bot', 'm')")

    assert count_live_armed() == {"strategies": 1, "bots": 1}


def test_equity_history_sums_net_live_pnl(forven_db):
    from forven.control_plane.status import get_equity_history

    _trade("E1", "S1", pnl_usd=10.0, net_pnl_pct=0.08, opened=_ago(days=3))
    _trade("P1", "S1", execution_type="paper", pnl_usd=500.0, opened=_ago(days=2))

    curve = get_equity_history()["curve"]

    assert [point["pnl"] for point in curve] == [4.0, 0]


def _blocked_exit(sid: str, at: datetime, reason: str) -> None:
    _scan(sid, at, signal_type="exit", matched=True, reason=reason)


def test_paper_fleet_uses_paper_stage_and_paper_trades(forven_db):
    from forven.api_domains.live_fleet import build_paper_fleet

    _strategy("S1")
    _strategy("P1", stage="paper")
    _strategy("P2", stage="paper_trading")
    _strategy("A1", stage="archived")
    for sid in ("S1", "P1", "P2", "A1"):
        _scan(sid, _ago(minutes=2))
    _trade("E1", "P1", execution_type="paper", status="OPEN", opened=_ago(hours=2))
    _trade("E2", "P1", execution_type="paper", pnl_usd=12.0, opened=_ago(days=2),
           signal_data='{"pnl_is_equity_fraction":true}')
    _trade("E3", "P1", execution_type="live", pnl_usd=99.0, opened=_ago(days=1))
    # Archived paper history stays out of the paper rollup.
    _trade("E4", "A1", execution_type="paper", pnl_usd=-500.0, opened=_ago(days=3))

    payload = build_paper_fleet(now=NOW)
    rows = _by_id(payload)

    assert payload["mode"] == "paper"
    assert set(rows) == {"P1", "P2"}
    assert rows["P1"]["state"] == "in_position"
    assert rows["P1"]["trades"]["closed"] == 1
    assert rows["P1"]["trades"]["net_pnl_usd"] == 12.0
    assert payload["realized"]["all"]["closed"] == 1
    assert payload["realized"]["all"]["net_pnl_usd"] == 12.0
    assert [fill["id"] for fill in payload["recent_fills"]] == ["E1", "E2"]
    assert payload["capacity"] is None and payload["live_bots_armed"] == 0


def test_refused_exits_split_by_open_position(forven_db):
    _strategy("S1")
    _scan("S1", _ago(minutes=1))
    _trade("E1", "S1", opened=_ago(days=5), closed=_ago(days=4))
    _blocked_exit("S1", _ago(days=4, hours=12), "could not resolve strategy instance")  # held
    _blocked_exit("S1", _ago(days=2), "could not resolve strategy instance")  # flat
    _scan("S1", _ago(days=1), signal_type="exit", matched=True, reason="no_actionable_position_or_order")

    exits = _by_id(build_live_fleet(now=NOW))["S1"]["blocked_exits"]

    assert exits["count"] == 2
    assert exits["positioned_count"] == 1
    assert exits["last_reason"] == "could not resolve strategy instance"
    assert exits["last_positioned_at"] == _ago(days=4, hours=12).strftime(SCANNER_TS)


def test_exit_refused_on_open_position_is_exit_blocked(forven_db):
    _strategy("S1")
    _strategy("S2")
    for sid in ("S1", "S2"):
        _scan(sid, _ago(minutes=1))
    _trade("E1", "S1", status="OPEN", opened=_ago(hours=6))
    _blocked_exit("S1", _ago(hours=2), "Live execution settings are unverified")
    # A refusal from before the current position opened does not strand it.
    _blocked_exit("S2", _ago(hours=9), "could not resolve strategy instance")
    _trade("E2", "S2", status="OPEN", opened=_ago(hours=6))

    rows = _by_id(build_live_fleet(now=NOW))

    assert rows["S1"]["state"] == "exit_blocked"
    assert rows["S2"]["state"] == "in_position"


def test_backtest_oos_is_served_with_each_strategy(forven_db):
    _strategy("S1")
    _strategy("S2")
    for sid in ("S1", "S2"):
        _scan(sid, _ago(minutes=1))
    with get_db() as conn:
        conn.execute(
            "UPDATE strategies SET metrics = ? WHERE id = 'S1'",
            ('{"out_of_sample": {"total_trades": 43, "win_rate": 0.4186, "backtest_months": 14.38, "profit_factor": 2.479}}',),
        )
        conn.execute("UPDATE strategies SET metrics = 'not json' WHERE id = 'S2'")

    rows = _by_id(build_live_fleet(now=NOW))

    assert rows["S1"]["backtest_oos"]["total_trades"] == 43
    assert rows["S1"]["backtest_oos"]["win_rate"] == 0.4186
    assert rows["S1"]["backtest_oos"]["avg_bars_held"] is None
    assert rows["S2"]["backtest_oos"] is None


def test_infinite_backtest_profit_factor_is_served_as_missing(forven_db):
    _strategy("S1")
    _scan("S1", _ago(minutes=1))
    with get_db() as conn:
        conn.execute(
            "UPDATE strategies SET metrics = ? WHERE id = 'S1'",
            ('{"out_of_sample": {"total_trades": 9, "profit_factor": Infinity}}',),
        )

    rows = _by_id(build_live_fleet(now=NOW))

    assert rows["S1"]["backtest_oos"]["total_trades"] == 9
    assert rows["S1"]["backtest_oos"]["profit_factor"] is None
    json.dumps(rows["S1"], allow_nan=False)


def test_unknown_fleet_mode_is_rejected(forven_db):
    import pytest

    from forven.api_domains.live_fleet import build_fleet

    with pytest.raises(ValueError):
        build_fleet("backtest", now=NOW)


CANDLE_FAIL = "candle fetch failed: Binance candle fetch failed for BTC/USDT:USDT 4h: binance 418 I'm a teapot"


def test_candle_outage_refusals_clear_after_a_healthy_scan(forven_db):
    _strategy("S1")  # held through the outage, scans healthy again since
    _strategy("S2")  # flat; entries refused during the outage, healthy since
    _strategy("S3")  # still in the outage: no healthy scan after the refusal
    _trade("E1", "S1", status="OPEN", opened=_ago(days=6))
    _blocked_exit("S1", _ago(days=5), CANDLE_FAIL)
    _scan("S1", _ago(days=4), signal_type="exit", matched=True, reason="evaluation_only")
    _scan("S1", _ago(minutes=1))
    _blocked_entry("S2", _ago(days=5), CANDLE_FAIL)
    _scan("S2", _ago(minutes=1))
    _trade("E3", "S3", status="OPEN", opened=_ago(days=6))
    _scan("S3", _ago(days=5))
    _blocked_exit("S3", _ago(minutes=2), CANDLE_FAIL)
    _blocked_entry("S3", _ago(minutes=2), CANDLE_FAIL)

    rows = _by_id(build_live_fleet(now=NOW))

    assert rows["S1"]["state"] == "in_position"
    assert rows["S1"]["blocked_exits"]["count"] == 0
    assert rows["S2"]["state"] == "watching"
    assert rows["S2"]["blocked_entries"]["count"] == 0
    assert rows["S3"]["state"] == "exit_blocked"
    assert rows["S3"]["blocked_entries"]["count"] == 1


def test_rule_refusals_do_not_clear_after_a_healthy_scan(forven_db):
    _strategy("S1")
    _trade("E1", "S1", status="OPEN", opened=_ago(days=1))
    _blocked_exit("S1", _ago(hours=6), "Live execution settings are unverified")
    _scan("S1", _ago(minutes=1))

    assert _by_id(build_live_fleet(now=NOW))["S1"]["state"] == "exit_blocked"


def test_live_fleet_clears_coin_conflicts_and_worst_case_when_netting_on(forven_db, monkeypatch):
    from forven import live_netting
    from forven.exchange import risk

    _strategy("S1")
    _strategy("S2")
    _scan("S1", _ago(minutes=1))
    _scan("S2", _ago(minutes=1))

    fake_report = {
        "margin_cap_pct": 80.0,
        "cohort_size": 2,
        "slice_usd": 100.0,
        "capacity_scale": 0.4,
        "conflicts": [{"coin": "DOGE", "sides": ["short"], "strategy_ids": ["S1", "S2"]}],
        "wallets": [
            {
                "wallet": "main",
                "sides": ["long", "short"],
                "equity_usd": 500.0,
                "capacity_usd": 400.0,
                "worst_case_margin_usd": 900.0,
                "over_capacity": True,
            }
        ],
    }
    monkeypatch.setattr(risk, "live_capacity_report", lambda _conn: {**fake_report, "wallets": [dict(fake_report["wallets"][0])]})
    monkeypatch.setattr(live_netting, "enabled", lambda: True)

    cap = build_live_fleet(now=NOW)["capacity"]
    assert cap["netting"] is True
    assert cap["conflicts"] == []
    assert cap["capacity_scale"] == 1.0
    assert cap["wallets"][0]["over_capacity"] is False
    assert cap["wallets"][0]["worst_case_margin_usd"] is None
    assert cap["wallets"][0]["equity_usd"] == 500.0

    # With netting off, the one-per-coin conflicts and worst-case margin stay intact.
    monkeypatch.setattr(live_netting, "enabled", lambda: False)
    cap_off = build_live_fleet(now=NOW)["capacity"]
    assert not cap_off.get("netting")
    assert len(cap_off["conflicts"]) == 1
    assert cap_off["capacity_scale"] == 0.4
    assert cap_off["wallets"][0]["over_capacity"] is True


def test_position_cap_refusals_stop_blocking_once_coins_are_shared(forven_db, monkeypatch):
    import forven.live_netting as netting

    _strategy("S1")
    _scan("S1", _ago(minutes=1))
    _blocked_entry(
        "S1", _ago(days=2),
        "BLOCKED BTC live — Max concurrent positions reached: 5/5. Close an existing position before opening a new one.",
    )

    monkeypatch.setattr(netting, "enabled", lambda: False)
    assert _by_id(build_live_fleet(now=NOW))["S1"]["state"] == "blocked"

    monkeypatch.setattr(netting, "enabled", lambda: True)
    row = _by_id(build_live_fleet(now=NOW))["S1"]
    assert row["state"] == "watching" and row["blocked_entries"]["count"] == 0


def test_system_paused_refusals_stop_blocking_once_resumed(forven_db, monkeypatch):
    import forven.exchange.risk as risk

    _strategy("S1")
    _scan("S1", _ago(minutes=1))
    _blocked_entry("S1", _ago(days=3), "BLOCKED DOGE live — System paused by operator")

    monkeypatch.setattr(risk, "is_system_paused", lambda: True)
    assert _by_id(build_live_fleet(now=NOW))["S1"]["state"] == "blocked"

    monkeypatch.setattr(risk, "is_system_paused", lambda: False)
    row = _by_id(build_live_fleet(now=NOW))["S1"]
    assert row["state"] == "watching" and row["blocked_entries"]["count"] == 0


def test_execution_contract_refusals_clear_once_binding_passes(forven_db, monkeypatch):
    import forven.strategies.execution_contract as ec

    engine_refusal = "Execution differs from its promotion backtest: engine changed; revalidation required"
    paper_engine_refusal = f"BLOCKED BTC open — {engine_refusal}"
    failed_open = "LIVE-KERNEL-OPEN BTC FAILED — refusing to open E7275 without a protective stop"

    for sid in ("S1", "S2", "S3", "S4"):
        _strategy(sid)
        _scan(sid, _ago(minutes=1))
    _strategy("P1", stage="paper")
    _scan("P1", _ago(minutes=1))

    # S1: engine-changed refusal only -> clears when binding passes, keeps history.
    _blocked_entry("S1", _ago(days=1), engine_refusal)
    # S2: older engine-changed refusal + drained failed-open refusal (S21229 shape).
    _blocked_entry("S2", _ago(hours=26), engine_refusal)
    _blocked_entry("S2", _ago(hours=22), failed_open)
    # S3: engine-changed refusal + another unrelated active refusal -> stays blocked.
    _blocked_entry("S3", _ago(days=1), engine_refusal)
    _blocked_entry("S3", _ago(days=2), "BLOCKED BTC live — book budget: holds $272; adding $332")
    # S4: open position whose exit was refused for unverified execution settings.
    _trade("E4", "S4", status="OPEN", opened=_ago(hours=6))
    _blocked_exit("S4", _ago(hours=2), "Live execution settings are unverified")
    # P1: paper-prefixed refusal.
    _blocked_entry("P1", _ago(days=1), paper_engine_refusal)

    # Binding still failing: everything remains blocked / exit_blocked.
    monkeypatch.setattr(ec, "execution_binding", lambda row, read_conn=None: ({}, engine_refusal))
    rows_fail = _by_id(build_live_fleet(now=NOW))
    assert rows_fail["S1"]["state"] == "blocked"
    assert rows_fail["S2"]["state"] == "blocked"
    assert rows_fail["S3"]["state"] == "blocked"
    assert rows_fail["S4"]["state"] == "exit_blocked"

    # Binding now passes (revalidated): S1, S2, S4, P1 clear while preserving history;
    # S3 stays blocked on its unrelated active refusal.
    monkeypatch.setattr(ec, "execution_binding", lambda row, read_conn=None: ({"version": 2}, None))
    rows_ok = _by_id(build_live_fleet(now=NOW))
    assert rows_ok["S1"]["state"] == "watching"
    assert rows_ok["S1"]["blocked_entries"]["count"] == 1
    assert rows_ok["S1"]["blocked_entries"]["in_force_at"] is None
    assert rows_ok["S2"]["state"] == "watching"
    assert rows_ok["S2"]["blocked_entries"]["count"] == 2
    assert rows_ok["S3"]["state"] == "blocked"
    assert rows_ok["S4"]["state"] == "in_position"
    assert rows_ok["S4"]["blocked_exits"]["positioned_count"] == 1

    from forven.api_domains.live_fleet import build_paper_fleet

    paper_rows = _by_id(build_paper_fleet(now=NOW))
    assert paper_rows["P1"]["state"] == "watching"
    assert paper_rows["P1"]["blocked_entries"]["count"] == 1


def test_execution_binding_check_fails_closed_on_error(forven_db, monkeypatch):
    import forven.strategies.execution_contract as ec

    _strategy("S1")
    _scan("S1", _ago(minutes=1))
    _blocked_entry("S1", _ago(days=1), "Execution differs from its promotion backtest: engine changed; revalidation required")

    def boom(row, read_conn=None):
        raise RuntimeError("db read failed")

    monkeypatch.setattr(ec, "execution_binding", boom)
    assert _by_id(build_live_fleet(now=NOW))["S1"]["state"] == "blocked"


def test_worker_queue_timeout_clears_after_a_healthy_scan(forven_db):
    queue_timeout = "run_strategy_execution failed: isolated signal worker queue timed out before execution"
    _strategy("S1")
    _strategy("S2")
    _strategy("S3")
    _blocked_entry("S1", _ago(days=3), queue_timeout)
    _scan("S1", _ago(minutes=1))
    _blocked_entry("S2", _ago(minutes=1), queue_timeout)
    _blocked_entry("S3", _ago(days=3), "run_strategy_execution failed: ZeroDivisionError: division by zero")
    _scan("S3", _ago(minutes=1))

    rows = _by_id(build_live_fleet(now=NOW))
    assert rows["S1"]["state"] == "watching"
    assert rows["S1"]["blocked_entries"]["count"] == 0
    assert rows["S2"]["state"] == "blocked"
    assert rows["S3"]["state"] == "blocked"  # real execution errors never auto-clear


def test_pool_retains_incumbent_size_history_but_not_its_authority() -> None:
    from forven.api_domains.live_fleet import _blocked_entries

    now = NOW.isoformat()
    older = _ago(hours=2).isoformat()
    size = {"ts": now, "block_reason": "below_minimum", "incumbent_size": 1}
    real = {"ts": older, "block_reason": "below_minimum", "incumbent_size": 0}
    assert _blocked_entries([size], NOW)["in_force_at"] == now
    history = _blocked_entries([size], NOW, pool=True)
    assert history["count"] == history["historical_sizing"] == 1
    assert history["last_reason"] == history["top_reason"] == "below_minimum"
    assert history["in_force_at"] is None
    assert _blocked_entries([size, real], NOW, pool=True)["in_force_at"] == older


def test_pool_does_not_dismiss_a_real_venue_minimum(forven_db, monkeypatch) -> None:
    monkeypatch.setenv("FORVEN_ALLOCATION_MODE", "pool")
    _strategy("S1")
    _blocked_entry("S1", _ago(minutes=5), "below_minimum")
    _scan("S1", _ago(minutes=1))
    assert _by_id(build_live_fleet(now=NOW))["S1"]["state"] == "blocked"
