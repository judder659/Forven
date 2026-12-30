"""Regression boundaries for the active shared-capital scanner. No venue access."""

from __future__ import annotations
import json
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from unittest.mock import Mock
import pytest
from forven import probation, scanner, shared_pool, paper_policy
from forven.db import get_db, get_db_immediate, kv_set, kv_get
from forven.exchange import hyperliquid as hl, risk
from forven.portfolio import (
    pool_access as access,
    execution_view,
    coverage_watch,
    paper_windows,
    guards,
)
from forven.portfolio.shared_stress import measure, exit_paths
from tests.test_portfolio_order_bounds import venue as venue, _registered
from tests.portfolio_fixtures import verified_mainnet
from tests.test_live_netting import ex as ex, _row as net_row
from forven import live_netting as netting
from forven.portfolio.sizing import perp_price_tick


def setup_account(eq: int = 10000) -> None:
    state = verified_mainnet(time.time(), eq)
    state["exchange_account"]["exposure_verified"] = True
    state["last_mark_check_at"] = time.time()
    kv_set("daemon_state", state)
    kv_set("risk_state", {"high_water_mark": eq})
    kv_set(
        "daily_risk",
        {"date": datetime.now(timezone.utc).date().isoformat(), "start_equity": eq},
    )
    kv_set("forven:settings", {"live_allocator": "pool"})


def seed(venue: Mock, monkeypatch: pytest.MonkeyPatch, age: int = 3) -> str:
    setup_account()
    tid = _registered(
        portfolio_signal_bar=datetime.fromtimestamp(
            time.time() - age, timezone.utc
        ).isoformat()
    )
    monkeypatch.setattr(scanner, "_resolve_hyperliquid_testnet", lambda: False)
    monkeypatch.setattr(
        "forven.strategies.execution_contract.execution_binding",
        lambda *a, **kw: ({"result_id": "R"}, None),
    )
    venue.update_leverage.return_value = {"status": "ok"}
    with get_db_immediate() as conn:
        conn.execute(
            "UPDATE strategy_probation SET bypassed_json='[]',state='active',size_pct=25 WHERE strategy_id='S1'"
        )
        row = dict(conn.execute("SELECT * FROM strategies WHERE id='S1'").fetchone())
        event = conn.execute(
            """INSERT INTO strategy_events(strategy_id,from_state,to_state,actor,created_at)
            VALUES('S1','paper','live_graduated','api',?)""",
            (row["stage_changed_at"],),
        ).lastrowid
        grant = {
            "scope": access.account(conn),
            "version": access.version(row),
            "stage_at": row["stage_changed_at"],
            "contract": access.identity({"result_id": "R"}),
            "event": event,
            "kind": "retained",
            "size_pct": 100,
            "proof": "test",
        }
        access.write(conn, access.APPROVALS, {"S1": grant})
        assert access.permission(conn, "S1") == (None, 1.0, None)
    return tid


def test_adopted_scanner_reaches_recording_sdk_once(
    venue: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    tid = seed(venue, monkeypatch)
    assert probation.entry_permission("S1") == (None, 1.0, None)
    result = scanner._execute_direct(
        "open", tid, "S1", "BTC", "long", 1, 100, stop_loss=95
    )
    assert result["filled_size"] == 1
    venue.bulk_orders.assert_called_once()
    venue.update_leverage.assert_called_once()


@pytest.mark.parametrize(
    "fault", ["scope", "contract", "expiry", "paused", "event", "deleted"]
)
def test_presend_refusals(
    venue: Mock, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    tid = seed(venue, monkeypatch, 15000 if fault == "expiry" else 3)
    with get_db_immediate() as conn:
        if fault == "scope":
            state = access.kv(conn, "daemon_state")
            state["exchange_account"]["account_scope"] = "other"
            access.write(conn, "daemon_state", state)
        if fault == "contract":
            conn.execute("UPDATE strategies SET params='changed' WHERE id='S1'")
        if fault == "event":
            conn.execute("DELETE FROM strategy_events WHERE strategy_id='S1'")
        if fault == "paused":
            conn.execute(
                "UPDATE strategy_probation SET state='paused' WHERE strategy_id='S1'"
            )
        if fault == "deleted":
            access.write(conn, access.APPROVALS, {})
    with pytest.raises(Exception):
        scanner._execute_direct("open", tid, "S1", "BTC", "long", 1, 100, stop_loss=95)
    venue.bulk_orders.assert_not_called()
    venue.update_leverage.assert_not_called()


def test_stress_budget_repro(venue: Mock) -> None:
    setup_account(1000)
    # Normal $150.15 order with $1.65 stop risk (~$17.40 emergency crash stress) passes the
    # separated 2.5% normal / 10% emergency / 3.5% per-coin emergency budgets.
    ok_normal, why_normal = risk.check_live_portfolio_budget(
        "BTC",
        "long",
        add_risk_usd=1.65,
        add_notional_usd=150.15,
        equity=1000,
        require_mainnet=True,
    )
    assert ok_normal, why_normal
    # Oversized single-coin notional ($350) still trips the 3.5% ($35.00) per-coin emergency cap.
    ok_over, why_over = risk.check_live_portfolio_budget(
        "BTC",
        "long",
        add_risk_usd=1.65,
        add_notional_usd=350.0,
        equity=1000,
        require_mainnet=True,
    )
    assert not ok_over and "35.00" in why_over, why_over
    rows = [
        dict(direction=d, asset="BTC", notional_usd=100, risk_usd=5)
        for d in ("short", "long")
    ]
    result = measure(rows, cost_bps=10)["BTC"]
    assert result["forward"] == D("10.2") and result["adverse"] > 31
    snap = shared_pool.pool_snapshot(
        1000, {"available": True, "positions": rows, "total_risk_usd": 10}
    )
    assert snap["adverse_stop_stress_usd"] == pytest.approx(
        float(result["adverse"]), abs=0.01
    )
    assert snap["normal_risk_used_usd"] == pytest.approx(10.2, abs=0.01)
    assert snap["normal_room_usd"] > 0
    assert snap["emergency_room_usd"] > 0 and snap["stress_room_usd"] == snap["emergency_room_usd"]
    assert snap["estimated_room_trades"] is not None and snap["estimated_room_trades"] > 0


def test_both_exit_orders_and_real_targets(forven_db: object) -> None:
    cfg = shared_pool.POOL_DEFAULTS
    long = {"units": 1, "direction": "long", "mark_price": 100, "stop_price": 95}
    short = {
        "units": 1,
        "direction": "short",
        "mark_price": 100,
        "stop_price": 105,
        "target_price": 90,
    }
    exit_paths([long, short], cfg)
    with pytest.raises(ValueError, match="surviving net"):
        exit_paths([long, dict(short, units=0.99)], cfg)
    for size, target, allowed in [(0.125, 90, True), (0.13, 75, False)]:
        assert (
            shared_pool.check_order_floors(
                units=size,
                price=100,
                worst_price=99,
                side="short",
                stop_price=105,
                take_profit=target,
            )[0]
            is allowed
        )


def test_inward_ticks(venue: Mock, monkeypatch: pytest.MonkeyPatch) -> None:
    setup_account()
    monkeypatch.setattr(hl, "_get_sz_decimals", lambda _: {"DOGE": 0})
    for buy in (True, False):
        px, _ = hl.entry_prices(
            "DOGE", 0.05001, buy=buy, stop=0.047712 if buy else 0.052308, url="fake"
        )
        assert D(str(px)) == (D("0.050239") if buy else D("0.049781"))


def test_scoped_exception_and_fingerprint(
    venue: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(venue, monkeypatch)
    with get_db_immediate() as conn:
        before = guards.generation(conn, "S1")
        terms = {
            "normal_stress_risk_usd": 1.6,
            "account_scope": "a",
            "strategy_version": "b",
            "policy_version": "v",
            "normal_terms": "reviewed-terms",
        }
        rec = dict(
            terms,
            terms=terms["normal_terms"],
            strategy_id="S1",
            max_loss_usd=1.6,
            granted_at=paper_policy._iso(paper_policy._now() - timedelta(hours=1)),
            expires_at=paper_policy._iso(paper_policy._now() + timedelta(hours=1)),
        )
        access.write(conn, access.EXCEPTIONS, {"S1": rec})
        assert guards.generation(conn, "S1") != before
        assert access.exception(conn, "S1", terms) == rec
        with pytest.raises(ValueError):
            access.exception(conn, "S1", {k: v for k, v in terms.items() if k != "normal_terms"})
        for k in terms:
            with pytest.raises(ValueError):
                access.exception(conn, "S1", {**terms, k: 3})
        rec["revoked_at"] = paper_policy._iso()
        access.write(conn, access.EXCEPTIONS, {"S1": rec})
        with pytest.raises(ValueError):
            access.exception(conn, "S1", terms)


def test_trial_rolls_back_and_get_does_not_graduate(
    venue: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(venue, monkeypatch)
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        g = access.checked(conn, "S1")
        quote = {
            "fit": "trial_fits",
            "recommended_tier_pct": 50,
            "terms": "terms",
            "contract": g["contract"],
            "paper_since": g["stage_at"],
            "asset": "BTC",
            "result_id": "R",
            "policy_version": access.policy(conn)["version_id"],
            "account_scope": g["scope"],
        }
        access.register(conn, "S1", quote, g["stage_at"], "api", "evidence")
        writes = conn.total_changes
        assert access.permission(conn, "S1")[1] == 0.5
        assert conn.total_changes == writes
        conn.rollback()
    assert not kv_get(access.TRIALS, {})
    assert probation.entry_permission("S1")[1] == 1


def test_dead_monitor_and_unverified_zero_net(
    venue: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup_account()
    from forven import live_netting

    live_netting._ensure_schema()
    now = int(time.time() * 1000)
    sweep = dict(
        network="mainnet", account="acct", at=now / 1000, positions={}, resting_stops={}
    )
    kv_set("forven:live_netting:last_sweep", sweep)
    rows = [
        dict(
            id=d,
            asset="BTC",
            opened_at="2026-12-24",
            book="main",
            fill_entry_price=100,
            size=1,
            direction=d,
            signal_data=json.dumps(
                dict(netting=True, netting_account="acct", stop_loss_price=95)
            ),
        )
        for d in ("long", "short")
    ]
    monkeypatch.setattr(coverage_watch, "open_rows", lambda conn: rows)
    with get_db() as conn:
        assert coverage_watch.inspect(conn, now) == []
        assert "mark monitoring stale" in coverage_watch.inspect(conn, now + 46_000)
        rows.pop()
        assert "BTC position_mismatch" in coverage_watch.inspect(conn, now)


def test_window_counts_only_healthy_intervals_and_locks_prefix(
    forven_db: object,
) -> None:
    setup_account()
    start = datetime.now(timezone.utc) - timedelta(days=4)
    with get_db() as conn:
        conn.executemany(
            "INSERT INTO scanner_signal_results(strategy_id,ts,signal_type,symbol,block_reason) VALUES('S',?,'evaluate','BTC','no_signal')",
            [
                ((start + timedelta(minutes=5 * n)).isoformat(),)
                for n in [*range(289), 860, 900]
            ],
        )
        assert paper_windows.monitored_days(conn, "S", start, paper_policy._now()) == 1
    sample = {
        "rows": [
            dict(id=str(n), closed_at="a", net=-1, entry=10, exit=9) for n in range(4)
        ],
        "unresolved": 0,
    }

    def check() -> dict:
        with get_db() as conn:
            return paper_windows.window(
                conn,
                "S",
                {"result_id": "x"},
                {"need_trades": 2, "need_days": 1},
                sample,
                1,
                3,
                access.policy(conn)["version_id"],
            )

    review = check()
    assert review["event"]["window"] == 4 and review["event"]["skipped"] == [2]
    paper_windows.record(review, False)
    assert check()["state"] == "waiting_for_next_window"
    sample["rows"][1]["net"] = 4
    assert check()["state"] == "evidence_changed"


def test_time_window_closes_at_next_bar() -> None:
    data = {
        "portfolio_timeframe": "4h",
        "portfolio_signal_bar": "2026-12-24 16:00:00+00:00",
    }
    end = execution_view.bar_end(data)
    execution_view.signal_window(data, end - 1)
    with pytest.raises(ValueError):
        execution_view.signal_window(data, end)


def test_evidence_missing_cost_or_denominator_is_not_a_pass(forven_db: object) -> None:
    data = [
        {"id": "a", "pnl_usd": 12, "initial_adverse_risk_usd": 5},
        {"id": "b", "pnl_usd": -3, "actual_cost_usd": 0.2, "modeled_cost_usd": 0.3},
    ]
    result = paper_policy.evaluate_r_cycle_metrics(
        data, policy={"r_loss_holds_enabled": True}
    )
    assert result["cycles"] == 0
    assert set(result["holds"]) == {
        "unverified_execution_costs",
        "missing_initial_risk_denominator",
    }


def test_only_reconciled_loss_earns_credit(
    venue: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    tid = seed(venue, monkeypatch)
    monkeypatch.setattr(scanner, "_resolve_hyperliquid_testnet", lambda: False)
    scanner._execute_direct("open", tid, "S1", "BTC", "long", 1, 100, stop_loss=95)
    with get_db_immediate() as conn:
        sent = int(time.time() * 1000) - 15000
        # Backdate the entire order, including its leverage confirmation.
        conn.execute(
            "UPDATE portfolio_strict_preflights SET claimed_ms=?,confirmed_ms=? WHERE trade_id=?",
            (sent - 1, sent, tid),
        )
        conn.execute(
            "UPDATE portfolio_strict_context SET netted=1,decision_id='D',at_ms=? WHERE trade_id=?",
            (sent - 1, tid),
        )
        conn.execute(
            "UPDATE portfolio_strict_submissions SET decision_id='D',submitted_ms=? WHERE trade_id=?",
            (sent, tid),
        )
        conn.execute(
            "INSERT OR REPLACE INTO portfolio_strict_acknowledgements(trade_id,venue_id,received_ms,price,units,evidence) VALUES(?, '1',?,'100','1',?)",
            (tid, sent + 300, json.dumps({"fill_price": "100", "filled_units": "1", "submitted_ms": sent})),
        )
        conn.execute(
            "INSERT OR REPLACE INTO portfolio_first_protection VALUES(?, 'disaster_stop',?)",
            (tid, sent + 1100),
        )
        sd = {
            "kernel_managed": True,
            "validation_result_id": "R",
            "portfolio_decision_id": "D",
            "entry_exchange_order_id": "1",
            "sizing_loss_at_stop_usd": 5,
            "close_reason": "stop_loss",
            "netting_close_mode": "reduce",
        }
        trade = {
            "id": tid,
            "strategy_id": "S1",
            "asset": "BTC",
            "direction": "long",
            "size": 1,
            "closed_at": time.time(),
            "fill_entry_price": 100,
            "fill_exit_price": 95,
            "signal_data": json.dumps(sd),
            "cost_source": "verified",
            "actual_cost_usd": 0.15,
            "modeled_cost_usd": 0.2,
            "verified_costs": {"fees_usd": 0.1, "funding_usd": 0.05, "net_usd": -5.15},
        }
        assert access.proof(conn, trade, {"result_id": "R"}, sent - 1)
        for bad in (
            {"signal_data": json.dumps(dict(sd, entry_exchange_order_id=None))},
            {"signal_data": json.dumps(dict(sd, entry_exchange_order_id="999"))},
            {"signal_data": json.dumps(dict(sd, entry_exchange_client_order_id="different"))},
            {"verified_costs": None},
            {"size": 0.9},
            {"fill_exit_price": 0},
            {"signal_data": json.dumps(dict(sd, emergency_ledger_adjustment=True))},
        ):
            with pytest.raises(ValueError):
                access.proof(conn, dict(trade, **bad), {"result_id": "R"}, sent - 1)
        conn.execute(
            "UPDATE portfolio_first_protection SET observed_ms=? WHERE trade_id=?",
            (sent + 11001, tid),
        )
        with pytest.raises(ValueError):
            access.proof(conn, trade, {"result_id": "R"}, sent - 1)


def test_prior_sender_hold_is_history_only_after_handoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.api_domains.live_fleet import _blocked_entries

    now = datetime.now(timezone.utc)
    since = now - timedelta(hours=1)
    row = {
        "ts": (since - timedelta(minutes=1)).isoformat(),
        "incumbent_size": 0,
        "block_reason": "SKIPPED BTC live — pool_owner_required",
    }
    monkeypatch.setenv("FORVEN_ALLOCATION_MODE", "slots")

    def latest(item: dict) -> dict:
        return _blocked_entries([item], now, pool=True, pool_since=since)

    assert latest(row)["in_force_at"] is None
    assert latest(row)["count"] == 1
    assert latest(dict(row, ts=now.isoformat()))["in_force_at"] == now.isoformat()
    assert latest(dict(row, block_reason="Venue rejection"))["in_force_at"] == row["ts"]
    monkeypatch.setenv("FORVEN_ALLOCATION_MODE", "pool")
    assert latest(row)["in_force_at"] == row["ts"]


def test_cached_idle_bars_count_without_bridging_missed_evaluations(
    forven_db: object,
) -> None:
    start = datetime(2026, 12, 1, tzinfo=timezone.utc)
    with get_db() as conn:
        conn.execute(
            "INSERT INTO strategies(id,name,timeframe) VALUES('SLOW','Slow','4h')"
        )
        conn.executemany(
            "INSERT INTO scanner_signal_results(strategy_id,ts,signal_type,symbol,block_reason) VALUES('SLOW',?,'evaluate','BTC','no_signal')",
            [
                ((start + timedelta(hours=n * 4, minutes=2)).isoformat(),)
                for n in range(7)
            ],
        )
        end = start + timedelta(days=2)
        assert paper_windows.monitored_days(conn, "SLOW", start, end) == 1
        conn.execute(
            "DELETE FROM scanner_signal_results WHERE strategy_id='SLOW' AND ts like '%12:02%'"
        )
        assert paper_windows.monitored_days(conn, "SLOW", start, end) == 0


@pytest.mark.parametrize("side,units", [("short", 3.95), ("long", 4.15), ("long", 8.3)])
def test_sweep_racing_entry_preserves_existing_stop(
    ex: Mock, monkeypatch: pytest.MonkeyPatch, side: str, units: float
) -> None:
    net_row("held", "S01", "short", 4.15, 210)
    ex.positions["SOL"] = -4.15
    assert netting.refresh_disaster_stop("SOL") == "placed"
    prior = dict(ex.stops)
    read = hl.get_open_orders

    def concurrent_entry(**kw: object) -> list:
        orders = read(**kw)
        net_row(
            "pending",
            "S02",
            side,
            units,
            220 if side == "short" else 180,
            extra={"entry_finalization_state": "order_pending"},
            hours_ago=0,
        )
        return orders

    monkeypatch.setattr(hl, "get_open_orders", concurrent_entry)
    assert netting.sweep()["stops"]["SOL"] == "pending"
    assert ex.stops == prior and not ex.cancelled
    assert netting.refresh_disaster_stop("SOL") == "pending"
    assert ex.stops == prior and not ex.cancelled


@pytest.mark.parametrize(
    "fault", ["ok", "price", "position", "account", "failure", "superseded"]
)
def test_pool_sweep_reads_back_replacement_without_replaying_orders(
    ex: Mock, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    net_row("held", "S01", "short", 4.15, 210)
    with get_db() as conn:
        conn.execute("UPDATE trades SET fill_entry_price=200 WHERE id='held'")
    ex.positions["SOL"] = -4.15
    monkeypatch.setattr(shared_pool, "pool_active", lambda: True)
    # This mainnet control needs the same wallet network at the adapter and
    # the netting layer. The shared fake otherwise defaults to testnet.
    monkeypatch.setattr(hl, "resolve_configured_testnet", lambda default_testnet=True: False)
    monkeypatch.setattr(hl, "_get_sz_decimals", lambda *a: {"SOL": 2})
    count = 0

    def orders(**kw: object) -> list:
        nonlocal count
        count += 1
        if count == 1:
            assert not ex.stops
            if fault == "position":
                ex.positions["SOL"] = -8.1
            return []
        assert count == 2
        if fault == "failure":
            raise OSError("timeout")
        if fault == "account":
            monkeypatch.setattr(netting, "_stop_account", lambda *_: "other")
        if fault == "superseded":
            netting._publish_sweep(time.time_ns(), {"read_failed": "newer"})
        ((oid, stop),) = ex.stops.items()
        return [
            dict(
                coin="SOL",
                oid=int(oid),
                side="B",
                sz="4.15",
                isTrigger=True,
                reduceOnly=True,
                orderType="Stop Market",
                triggerPx="223"
                if fault == "price"
                else str(perp_price_tick(stop["price"], 2)),
            )
        ]

    monkeypatch.setattr(hl, "get_open_orders", orders)
    assert netting.sweep(testnet=False)["stops"]["SOL"] == "placed"
    assert count == 2 and len(ex.stops) == 1 and not ex.cancelled
    proof = kv_get(netting.SWEEP_KV_KEY)
    if fault == "ok":
        assert proof["resting_stops"] == {"SOL": next(iter(ex.stops))}
        assert "SOL" in proof["resting_stop_ticks"]
    else:
        assert not proof.get("resting_stops")
        if fault == "failure":
            assert proof["read_failed"] == "orders"
        if fault == "superseded":
            assert proof["read_failed"] == "newer"


def test_verified_stop_read_is_not_a_cooldown_override(venue: Mock) -> None:
    from forven.api_domains.live_fleet import _protection_history, _blocked_entries

    net_row("pending", "S1", "long", 2, 190)
    now = datetime.now(timezone.utc)
    then = now - timedelta(minutes=16)
    reason = (
        "refusing to open pending: protection_unknown. Reconcile live positions first."
    )
    row = dict(
        ts=then.isoformat(),
        incumbent_size=0,
        block_reason=f"LIVE-KERNEL-OPEN SOL FAILED — {reason}",
    )
    with get_db() as conn:
        conn.execute(
            "UPDATE trades SET status='FAILED',closed_at=?, failure_reason=? WHERE id='pending'",
            (then.isoformat(), reason),
        )

        def summary(at: datetime | None, settings: dict) -> dict:
            rows = _protection_history(conn, "S1", [row], now, at, settings)
            return _blocked_entries(rows, now, pool=True)

        assert summary(None, {})["in_force_at"]
        assert summary(then, {})["in_force_at"]
        assert summary(now, {"live_failed_open_cooldown_minutes": 20})["in_force_at"]
        assert summary(now, {"live_failed_open_max_attempts": 1})["in_force_at"]
        assert summary(now, {})["in_force_at"] is None
        assert summary(now, {})["count"] == 1
        conn.execute("UPDATE trades SET fill_entry_price=200 WHERE id='pending'")
        assert summary(now, {})["in_force_at"]


def test_pool_scanner_rechecks_stop_evidence_before_claim(
    venue: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    tid = seed(venue, monkeypatch)
    original = guards.entry_hold
    checks = []

    def hold(*args: object, **kwargs: object) -> str | None:
        if tid in kwargs.get("exclude", ()):
            checks.append(kwargs)
            if len(checks) == 1:
                return "protection_unknown"
            if len(checks) == 2:
                return "position_mismatch"
        return original(*args, **kwargs)

    readback = Mock(return_value=True)
    monkeypatch.setattr(guards, "entry_hold", hold)
    monkeypatch.setattr(netting, "confirm_replacement_stops", readback)
    monkeypatch.setattr(netting, "active_for", lambda *_: True)
    with pytest.raises(scanner.LiveOpenRefused, match="position_mismatch"):
        scanner._execute_direct("open", tid, "S1", "BTC", "long", 1, 100, stop_loss=95)
    readback.assert_called_once()
    venue.bulk_orders.assert_not_called()
    venue.update_leverage.assert_not_called()


def test_adopted_reporting_does_not_use_the_archived_quarter_size(
    venue: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.portfolio import observation, book
    from forven.db import get_db_best_effort

    tid = seed(venue, monkeypatch)
    with get_db() as conn:
        conn.execute(
            "UPDATE trades SET signal_data=json_set(signal_data,'$.portfolio_stage','probation') WHERE id=?",
            (tid,),
        )
        before = conn.total_changes
        assert access.reporting_stages(conn, {"S1", "missing"}) == {"S1": ("graduated", "100")}
        view = book.read(conn)
        assert view["legs"][0]["stage"] == "graduated"
        assert conn.total_changes == before
    with observation.observe({"S1"}, [], get_db_best_effort):
        observation.note("candidate", "S1", {}, "BTC", "long", "bar", {}, 100, 50, 1, "kernel")
        observation.note("report", "S1", {}, [])
    with get_db() as conn:
        data = json.loads(conn.execute("SELECT payload FROM portfolio_decisions ORDER BY rowid DESC").fetchone()[0])
        assert (data["stage"], data["stage_pct"]) == ("graduated", "100")


def test_observed_trigger_requires_current_wallet_id_and_tick() -> None:
    stop = dict(coin="AVAX", oid="7", price=6.42451)
    sweep = dict(
        network="mainnet", account="wallet", at=datetime.now(timezone.utc).isoformat(),
        resting_stop_ticks={"AVAX": dict(oid="7", price="6.4245", size_decimals=2)},
        resting_stops={"AVAX": "7"},
    )
    assert netting._display_trigger(stop, sweep, "wallet") == "6.4245"
    assert netting._display_trigger(stop, sweep, "different") is None
    assert netting._display_trigger(dict(stop, oid="8"), sweep, "wallet") is None
    assert netting._display_trigger(stop, dict(sweep, at="2022-01-01"), "wallet") is None
    sweep["resting_stop_ticks"]["AVAX"]["price"] = "6.4244"
    assert netting._display_trigger(stop, sweep, "wallet") is None


def test_only_replace_own_current_protection_alert(monkeypatch: pytest.MonkeyPatch) -> None:
    command = Mock(return_value=Mock(stdout="43\n"))
    monkeypatch.setattr(coverage_watch.subprocess, "run", command)
    assert coverage_watch.desktop_alert("DOGE protection_unknown", None) == "43"
    first = command.call_args.args[0]
    assert "critical" in first and not any("--replace" in arg for arg in first)
    assert "DOGE stop verification pending" in first[-1]
    assert coverage_watch.desktop_alert("coverage confirmed", "43") is None
    final = command.call_args.args[0]
    assert "normal" in final and "--replace-id=43" in final
