"""Automatic read-only netted-cost verification sweep and scheduler dispatch."""
from __future__ import annotations

import asyncio
import json
import threading
from datetime import datetime, timedelta
from typing import Any

import pytest

from forven import db, probation, scheduler
from forven import probation_costs as costs
from forven.strategies import registry
from forven.strategies.builtin.rsi_momentum import RSIMomentumStrategy
from forven.strategies.live_revalidation import accept_live_execution_baseline
from tests.test_execution_check import _persist_backtest
from tests.test_probation_review_history import _REVIEW, _close
from tests.test_promotion_execution_contract import _live_baseline_fixture


def _seed_probation_strategy(monkeypatch: pytest.MonkeyPatch, *, state: str = "active") -> tuple[str, str]:
    registry.discover(include_custom=False)
    monkeypatch.setitem(registry._TYPE_MAP, "rsi_momentum", RSIMomentumStrategy)
    monkeypatch.setattr(probation, "backtest_returns", lambda *a, **kw: ([-0.02, 0.01, 0.03] * 40, {}))
    monkeypatch.setattr(probation, "blocks_new_entries", lambda sid: None)
    row, original = _live_baseline_fixture()
    sid = str(row["id"])
    report_id = f"report-{sid}"
    started = (_REVIEW - timedelta(days=5)).isoformat()
    with db.get_db() as conn:
        conn.execute("UPDATE strategies SET stage_changed_at=?, status='live_graduated' WHERE id=?", (started, sid))
        conn.execute("UPDATE strategy_events SET created_at=? WHERE strategy_id=?", (started, sid))
        probation.record_admission(conn, sid, actor="user", entered_at=started, size=25, bypassed=[], probation=True)
        if state != "active":
            conn.execute("UPDATE strategy_probation SET state=? WHERE strategy_id=?", (state, sid))
    accept_live_execution_baseline(sid, original, actor="user", reason="First report")
    _persist_backtest(sid, report_id, json.loads(row["params"]))
    accept_live_execution_baseline(sid, report_id, actor="ui", reason="Same settings, new report")
    with db.get_db() as conn:
        for result_id, at in ((original, _REVIEW - timedelta(days=4)), (report_id, _REVIEW)):
            conn.execute(
                "UPDATE backtest_results SET created_at=? WHERE result_id=?",
                ((at - timedelta(minutes=1)).isoformat(), result_id),
            )
            conn.execute(
                "UPDATE strategy_events SET created_at=? WHERE strategy_id=? AND from_state=to_state "
                "AND json_extract(details_json,'$.execution_validation.result_id')=?",
                (at.isoformat(), sid, result_id),
            )
    return sid, report_id


def _add_netted_trade(
    sid: str,
    report_id: str,
    *,
    hour_id: int,
    start: datetime,
    end: datetime,
    entry_oid: int,
    exit_oid: int,
    account: str = "a",
    include_fee: bool = True,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    _close(sid, report_id, hour_id, 0.94)
    with db.get_db() as conn:
        sd = json.loads(conn.execute("SELECT signal_data FROM trades WHERE id=?", (str(hour_id),)).fetchone()[0])
        sd.update(
            netting=True,
            netting_account=account,
            netting_close_account=account,
            netting_close_mode="reduce",
            entry_exchange_order_id=str(entry_oid),
            exit_exchange_order_id=str(exit_oid),
        )
        sd.pop("funding_complete", None)
        sd.pop("funding_usd", None)
        conn.execute(
            "UPDATE trades SET signal_data=?, opened_at=?, closed_at=? WHERE id=?",
            (json.dumps(sd), start.isoformat(), end.isoformat(), str(hour_id)),
        )
    entry_fill: dict[str, Any] = {
        "coin": "ETH",
        "oid": entry_oid,
        "tid": entry_oid + 200,
        "side": "B",
        "time": int(start.timestamp() * 1000),
        "sz": "1",
        "px": "100",
        "fee": "0.04",
        "feeToken": "USDC",
    }
    if not include_fee:
        entry_fill.pop("fee")
    exit_fill: dict[str, Any] = {
        "coin": "ETH",
        "oid": exit_oid,
        "tid": exit_oid + 200,
        "side": "A",
        "time": int(end.timestamp() * 1000),
        "sz": "1",
        "px": "101",
        "fee": "0.04",
        "feeToken": "USDC",
    }
    hourly = end.replace(minute=0, second=0, microsecond=0)
    funding = [
        {
            "time": int(hourly.timestamp() * 1000) + 20,
            "delta": {"type": "funding", "coin": "ETH", "szi": "1", "usdc": "-0.20", "fundingRate": "0.002"},
        }
    ]
    return [entry_fill, exit_fill], funding


def test_review_all_pending_shares_single_read_across_combined_window(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid1, rep1 = _seed_probation_strategy(monkeypatch, state="active")
    sid2, rep2 = _seed_probation_strategy(monkeypatch, state="paused")
    _seed_probation_strategy(monkeypatch, state="active")  # no pending trades

    start1 = (_REVIEW + timedelta(hours=3)).replace(minute=5, second=4, microsecond=0)
    end1 = start1 + timedelta(minutes=70)
    start2 = (_REVIEW + timedelta(hours=8)).replace(minute=5, second=4, microsecond=0)
    end2 = start2 + timedelta(minutes=70)

    fills1, funding1 = _add_netted_trade(sid1, rep1, hour_id=1, start=start1, end=end1, entry_oid=10, exit_oid=12)
    fills2, funding2 = _add_netted_trade(sid2, rep2, hour_id=2, start=start2, end=end2, entry_oid=20, exit_oid=22)

    calls: list[tuple[bool, str, datetime, datetime]] = []

    def fake_read(network: bool, account: str, first: datetime, last: datetime) -> tuple[list, list]:
        calls.append((network, account, first, last))
        return fills1 + fills2, funding1 + funding2

    monkeypatch.setattr(costs, "_account", lambda: (True, "a"))
    monkeypatch.setattr(costs, "_read_account", fake_read)

    with db.get_db() as conn:
        raw_trades = [tuple(r) for r in conn.execute("SELECT * FROM trades ORDER BY id").fetchall()]
        raw_probation = [
            tuple(r) for r in conn.execute("SELECT * FROM strategy_probation ORDER BY strategy_id").fetchall()
        ]

    summary = costs.review_all_pending()
    assert summary == {
        "checked_strategies": 2,
        "verified_trades": 2,
        "held_trades": 0,
        "skipped_stale": 0,
        "errors": 0,
    }
    assert calls == [(True, "a", start1, end2)]
    assert "1" in (db.kv_get(costs._KEY + sid1) or {})
    assert "2" in (db.kv_get(costs._KEY + sid2) or {})

    with db.get_db() as conn:
        assert [tuple(r) for r in conn.execute("SELECT * FROM trades ORDER BY id").fetchall()] == raw_trades
        assert [
            tuple(r) for r in conn.execute("SELECT * FROM strategy_probation ORDER BY strategy_id").fetchall()
        ] == raw_probation

    # Re-running after verification does not query the venue again.
    again = costs.review_all_pending()
    assert again == {
        "checked_strategies": 0,
        "verified_trades": 0,
        "held_trades": 0,
        "skipped_stale": 0,
        "errors": 0,
    }
    assert len(calls) == 1


def test_review_all_pending_holds_mismatch_without_aborting_siblings(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid_a, rep_a = _seed_probation_strategy(monkeypatch)
    sid_b, rep_b = _seed_probation_strategy(monkeypatch)

    t1 = (_REVIEW + timedelta(hours=3)).replace(minute=5, second=4, microsecond=0)
    t2 = (_REVIEW + timedelta(hours=6)).replace(minute=5, second=4, microsecond=0)
    t3 = (_REVIEW + timedelta(hours=9)).replace(minute=5, second=4, microsecond=0)

    # Trade 1 on sid_a is missing fee (held); trade 2 on sid_a and trade 3 on sid_b are valid.
    fills1, funding1 = _add_netted_trade(
        sid_a, rep_a, hour_id=1, start=t1, end=t1 + timedelta(minutes=70), entry_oid=10, exit_oid=12, include_fee=False,
    )
    fills2, funding2 = _add_netted_trade(
        sid_a, rep_a, hour_id=2, start=t2, end=t2 + timedelta(minutes=70), entry_oid=20, exit_oid=22,
    )
    fills3, funding3 = _add_netted_trade(
        sid_b, rep_b, hour_id=3, start=t3, end=t3 + timedelta(minutes=70), entry_oid=30, exit_oid=32,
    )

    monkeypatch.setattr(costs, "_account", lambda: (True, "a"))
    monkeypatch.setattr(costs, "_read_account", lambda *a: (fills1 + fills2 + fills3, funding1 + funding2 + funding3))

    notified: list[dict[str, Any]] = []

    def fake_notify(event_type: str, **kwargs: Any) -> dict[str, Any]:
        notified.append({"event_type": event_type, **kwargs})
        raise RuntimeError("notification backend offline")

    summary = costs.review_all_pending(notify=fake_notify)
    assert summary == {
        "checked_strategies": 2,
        "verified_trades": 2,
        "held_trades": 1,
        "skipped_stale": 0,
        "errors": 0,
    }
    saved_a = db.kv_get(costs._KEY + sid_a) or {}
    saved_b = db.kv_get(costs._KEY + sid_b) or {}
    assert "1" not in saved_a
    assert "2" in saved_a
    assert "3" in saved_b
    assert len(notified) == 1
    assert notified[0]["severity"] == "warn"
    assert sid_a in str(notified[0]["dedupe_key"])


@pytest.mark.parametrize("change", ["evidence_version", "entered_at", "account"])
def test_review_all_pending_skips_stale_snapshot_safely(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    sid, rep = _seed_probation_strategy(monkeypatch)
    start = (_REVIEW + timedelta(hours=3)).replace(minute=5, second=4, microsecond=0)
    end = start + timedelta(minutes=70)
    fills, funding = _add_netted_trade(sid, rep, hour_id=1, start=start, end=end, entry_oid=10, exit_oid=12)

    monkeypatch.setattr(costs, "_account", lambda: (True, "a"))

    def race(*args: Any) -> tuple[list, list]:
        if change == "evidence_version":
            with db.get_db_immediate(timeout_seconds=0.1) as conn:
                conn.execute("UPDATE trades SET fees_pct=0.3 WHERE id='1'")
        elif change == "entered_at":
            with db.get_db_immediate(timeout_seconds=0.1) as conn:
                shifted = (_REVIEW - timedelta(days=4)).isoformat()
                conn.execute("UPDATE strategy_probation SET entered_at=? WHERE strategy_id=?", (shifted, sid))
        else:
            monkeypatch.setattr(costs, "_account", lambda: (True, "changed"))
        return fills, funding

    monkeypatch.setattr(costs, "_read_account", race)

    summary = costs.review_all_pending()
    assert summary == {
        "checked_strategies": 1,
        "verified_trades": 0,
        "held_trades": 0,
        "skipped_stale": 1,
        "errors": 0,
    }
    assert not db.kv_get(costs._KEY + sid)


def test_review_all_pending_releases_db_locks_during_read_account(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid, rep = _seed_probation_strategy(monkeypatch)
    start = (_REVIEW + timedelta(hours=3)).replace(minute=5, second=4, microsecond=0)
    end = start + timedelta(minutes=70)
    fills, funding = _add_netted_trade(sid, rep, hour_id=1, start=start, end=end, entry_oid=10, exit_oid=12)

    monkeypatch.setattr(costs, "_account", lambda: (True, "a"))
    checked_locks = False

    def verify_unlocked(*args: Any) -> tuple[list, list]:
        nonlocal checked_locks
        assert getattr(db._KV_READ_LOCAL, "connection", None) is None
        assert getattr(db._KV_WRITE_LOCAL, "connection", None) is None
        with db.get_db_immediate(timeout_seconds=0.1) as conn:
            assert conn.execute("SELECT 1").fetchone()[0] == 1
        with db.kv_write_scope(timeout_seconds=0.1) as conn:
            assert conn.execute("SELECT 1").fetchone()[0] == 1
        checked_locks = True
        return fills, funding

    monkeypatch.setattr(costs, "_read_account", verify_unlocked)

    summary = costs.review_all_pending()
    assert checked_locks is True
    assert summary["verified_trades"] == 1


def test_review_all_pending_handles_no_account_errors_and_cap(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid1, rep1 = _seed_probation_strategy(monkeypatch)
    sid2, rep2 = _seed_probation_strategy(monkeypatch)
    start1 = (_REVIEW + timedelta(hours=3)).replace(minute=5, second=4, microsecond=0)
    start2 = (_REVIEW + timedelta(hours=6)).replace(minute=5, second=4, microsecond=0)
    fills1, funding1 = _add_netted_trade(
        sid1, rep1, hour_id=1, start=start1, end=start1 + timedelta(minutes=70), entry_oid=10, exit_oid=12,
    )
    fills2, funding2 = _add_netted_trade(
        sid2, rep2, hour_id=2, start=start2, end=start2 + timedelta(minutes=70), entry_oid=20, exit_oid=22,
    )

    # No configured netting account -> clean no-op without calling venue.
    monkeypatch.setattr(costs, "_account", lambda: (True, None))
    monkeypatch.setattr(costs, "_read_account", lambda *a: pytest.fail("should not query without account"))
    assert costs.review_all_pending() == {
        "checked_strategies": 0,
        "verified_trades": 0,
        "held_trades": 0,
        "skipped_stale": 0,
        "errors": 0,
    }

    # Venue read failure / missing credentials -> clean error count, no crash or KV write.
    monkeypatch.setattr(costs, "_account", lambda: (True, "a"))

    def fail_read(*args: Any) -> tuple[list, list]:
        raise RuntimeError("missing credential secret")

    monkeypatch.setattr(costs, "_read_account", fail_read)
    err_summary = costs.review_all_pending()
    assert err_summary == {
        "checked_strategies": 0,
        "verified_trades": 0,
        "held_trades": 0,
        "skipped_stale": 0,
        "errors": 1,
    }
    assert not db.kv_get(costs._KEY + sid1)
    assert not db.kv_get(costs._KEY + sid2)

    # Cap to max_strategies=1.
    monkeypatch.setattr(costs, "_read_account", lambda *a: (fills1 + fills2, funding1 + funding2))
    capped = costs.review_all_pending(max_strategies=1)
    assert capped == {
        "checked_strategies": 1,
        "verified_trades": 1,
        "held_trades": 0,
        "skipped_stale": 0,
        "errors": 0,
    }


def test_scheduler_registers_and_dispatches_probation_cost_verify(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert "forven-probation-cost-verify" in scheduler._DEFAULT_JOB_IDS
    assert "probation_cost_verify" in scheduler._BACKGROUND_SCHEDULER_JOB_KINDS

    scheduler.seed_forven_jobs()
    with db.get_db() as conn:
        row = dict(
            conn.execute("SELECT * FROM scheduler_jobs WHERE id = 'forven-probation-cost-verify'").fetchone()
        )
    assert row["enabled"] == 1
    assert row["schedule_type"] == "interval"
    assert row["schedule_expr"] == "3600000"
    assert json.loads(row["payload"]) == {"kind": "probation_cost_verify"}

    # Reconcile adds only the new row on pre-existing installs without resetting operator flags.
    with db.get_db() as conn:
        conn.execute("DELETE FROM scheduler_jobs WHERE id = 'forven-probation-cost-verify'")
        conn.execute("UPDATE scheduler_jobs SET enabled = 0 WHERE id = 'forven-weekly-review'")
    assert scheduler.reconcile_forven_jobs() == {"removed": 0, "added": 0}
    with db.get_db() as conn:
        enabled = {r["id"]: r["enabled"] for r in conn.execute("SELECT id, enabled FROM scheduler_jobs")}
    assert enabled["forven-probation-cost-verify"] == 1
    assert enabled["forven-weekly-review"] == 0

    # Dispatch executes review_all_pending off the event loop thread.
    main_thread = threading.get_ident()
    seen: list[tuple[int, dict[str, Any]]] = []

    def fake_review_all(**kwargs: Any) -> dict[str, Any]:
        seen.append((threading.get_ident(), kwargs))
        return {
            "checked_strategies": 3,
            "verified_trades": 2,
            "held_trades": 1,
            "skipped_stale": 0,
            "errors": 0,
        }

    monkeypatch.setattr(costs, "review_all_pending", fake_review_all)
    job = {
        "id": "forven-probation-cost-verify",
        "name": "Probation Netted-Cost Verification",
        "command": "probation-cost-verify",
        "payload": json.dumps({"kind": "probation_cost_verify"}),
    }
    status, note = asyncio.run(scheduler.run_job(job))
    assert status == "ok"
    assert note == "2 verified, 1 held, 0 stale, 0 error(s)"
    assert len(seen) == 1
    assert seen[0][0] != main_thread
    assert set(seen[0][1]) == {"max_strategies", "notify"}
    assert seen[0][1]["max_strategies"] == 50
    assert callable(seen[0][1]["notify"])
    monkeypatch.setattr(costs, "review_all_pending", lambda **kw: {"errors": 1})
    status, note = asyncio.run(scheduler.run_job(job))
    assert status == "error"
    assert "1 error(s)" in note


@pytest.mark.parametrize("mode", ["kill_switch_flatten", "disaster_stop"])
def test_automatic_verification_of_shared_emergency_exit(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    sid, report = _seed_probation_strategy(monkeypatch)
    start = (_REVIEW + timedelta(hours=3)).replace(minute=15, second=4, microsecond=0)
    end = start + timedelta(minutes=70)
    fills, funding = _add_netted_trade(sid, report, hour_id=1, start=start, end=end, entry_oid=10, exit_oid=12)
    earlier = start - timedelta(minutes=10)
    with db.get_db() as conn:
        sd = json.loads(conn.execute("SELECT signal_data FROM trades WHERE id='1'").fetchone()[0])
        sd["netting_close_mode"] = mode
        if mode == "kill_switch_flatten":
            sd["close_reason"] = "kill_switch"
            sd.pop("exit_exchange_order_id")
            sd["exit_exchange_order_ids"] = ["12", "13"]
            fills.append({**fills[1], "oid": 13, "tid": 213})
        else:
            sd.update(close_reason=mode, netting_disaster_stop_oid="12", netting_exchange_filled_at=end.isoformat())
            fills[1].update(sz="2", fee="0.08")
        conn.execute("UPDATE trades SET net_pnl_pct=NULL, fees_pct=NULL, signal_data=? WHERE id='1'", (json.dumps(sd),))
        sd["entry_exchange_order_id"] = "11"
        conn.execute("""INSERT INTO trades(id,strategy,strategy_id,execution_type,asset,opened_at,closed_at,status,
                        direction,size,fill_entry_price,fill_exit_price,signal_data)
                        SELECT 'peer','other','other','live',asset,?,closed_at,'CLOSED','long',1,100,101,?
                        FROM trades WHERE id='1'""", (earlier.isoformat(), json.dumps(sd)))
    fills.append({**fills[0], "time": int(earlier.timestamp() * 1000), "oid": 11, "tid": 211})
    funding[0]["delta"].update(szi="2", usdc="-0.4")

    def fake_read(network: bool, account: str, first: datetime, last: datetime) -> tuple[list, list]:
        assert first == earlier and last == end
        return fills, funding

    monkeypatch.setattr(costs, "_account", lambda: (True, "a"))
    monkeypatch.setattr(costs, "_read_account", fake_read)
    summary = costs.review_all_pending()
    assert summary["verified_trades"] == 1 and not summary["errors"]
    record = probation.live_record(sid, probation.get_record(sid))
    assert record["live_net_usd"] == pytest.approx(0.72)
    assert record["cost_reviews_verified"] == 1 and not record["unresolved_trades"]
    with db.get_db() as conn:
        conn.execute("UPDATE trades SET signal_data=json_set(signal_data,'$.netting_close_mode','reduce') WHERE id='peer'")
    assert probation.live_record(sid, probation.get_record(sid))["cost_reviews_verified"] == 0


def test_capped_sweep_rotates_past_permanent_holds(forven_db: object, monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = sorted([_seed_probation_strategy(monkeypatch), _seed_probation_strategy(monkeypatch)])
    start = (_REVIEW + timedelta(hours=3)).replace(minute=5, second=4, microsecond=0)
    bad_fills, bad_funding = _add_netted_trade(
        *first, hour_id=1, start=start, end=start + timedelta(minutes=70), entry_oid=10, exit_oid=12, include_fee=False,
    )
    start += timedelta(hours=3)
    fills, funding = _add_netted_trade(
        *second, hour_id=2, start=start, end=start + timedelta(minutes=70), entry_oid=20, exit_oid=22,
    )
    monkeypatch.setattr(costs, "_account", lambda: (True, "a"))
    monkeypatch.setattr(costs, "_read_account", lambda *a: (fills + bad_fills, funding + bad_funding))
    assert costs.review_all_pending(max_strategies=1)["held_trades"] == 1
    assert costs.review_all_pending(max_strategies=1)["verified_trades"] == 1
    assert costs.review_all_pending(max_strategies=1)["held_trades"] == 1
    assert not db.kv_get(costs._KEY + first[0])
    assert "2" in db.kv_get(costs._KEY + second[0])


def test_probation_cost_held_policy_dedupes_hourly_repeats_and_alerts_on_new_trade(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.notification_policy import resolve_notification_policy
    from forven.notifications import emit_notification

    policy = resolve_notification_policy(
        {"event_type": "probation_cost_held", "severity": "warn", "metadata": {"execution_type": "live"}}
    )
    assert policy["cooldown_seconds"] == 86400

    sid, rep = _seed_probation_strategy(monkeypatch)
    t1 = (_REVIEW + timedelta(hours=3)).replace(minute=5, second=4, microsecond=0)
    fills1, funding1 = _add_netted_trade(
        sid, rep, hour_id=1, start=t1, end=t1 + timedelta(minutes=70), entry_oid=10, exit_oid=12, include_fee=False,
    )
    monkeypatch.setattr(costs, "_account", lambda: (True, "a"))
    monkeypatch.setattr(costs, "_read_account", lambda *a: (fills1, funding1))

    # First sweep stores/emits; immediate repeat with same held trade + reason is suppressed.
    costs.review_all_pending(notify=emit_notification)
    costs.review_all_pending(notify=emit_notification)
    with db.get_db() as conn:
        statuses = [
            r["status"]
            for r in conn.execute(
                "SELECT status FROM notifications WHERE event_type = 'probation_cost_held' ORDER BY id ASC"
            ).fetchall()
        ]
    assert len(statuses) == 2
    assert statuses[0] in ("stored", "delivered", "new")
    assert statuses[1] == "suppressed"

    # A second held trade on the same strategy gets a distinct dedupe key and alerts immediately.
    t2 = (_REVIEW + timedelta(hours=6)).replace(minute=5, second=4, microsecond=0)
    fills2, funding2 = _add_netted_trade(
        sid, rep, hour_id=2, start=t2, end=t2 + timedelta(minutes=70), entry_oid=20, exit_oid=22, include_fee=False,
    )
    monkeypatch.setattr(costs, "_read_account", lambda *a: (fills1 + fills2, funding1 + funding2))
    costs.review_all_pending(notify=emit_notification)
    with db.get_db() as conn:
        statuses = [
            r["status"]
            for r in conn.execute(
                "SELECT status FROM notifications WHERE event_type = 'probation_cost_held' ORDER BY id ASC"
            ).fetchall()
        ]
    assert len(statuses) == 3
    assert statuses[2] in ("stored", "delivered", "new")

    # Once both trades verify, open probation_cost_held notifications for the strategy auto-acknowledge.
    fills1[0]["fee"] = "0.04"
    fills2[0]["fee"] = "0.04"
    summary = costs.review_all_pending(notify=emit_notification)
    assert summary["verified_trades"] == 2 and summary["held_trades"] == 0
    with db.get_db() as conn:
        open_count = conn.execute(
            "SELECT COUNT(*) FROM notifications WHERE event_type = 'probation_cost_held' "
            "AND status NOT IN ('acknowledged', 'suppressed')"
        ).fetchone()[0]
    assert open_count == 0


@pytest.mark.parametrize("before", [True, False])
def test_pool_local_entry_refusal_is_not_exposure(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, before: bool,
) -> None:
    from forven.notifications import emit_notification

    sid, report = _seed_probation_strategy(monkeypatch)
    start = (_REVIEW + timedelta(hours=3)).replace(minute=5, second=4, microsecond=0)
    end = start + timedelta(minutes=70)
    fills, funding = _add_netted_trade(sid, report, hour_id=1, start=start, end=end, entry_oid=10, exit_oid=12)
    monkeypatch.setattr(costs, "_account", lambda: (True, "a"))
    monkeypatch.setattr(costs, "_read_account", lambda *a: (fills, funding))
    db.kv_set("forven:settings", {"live_allocator": "pool"})
    at = start - timedelta(seconds=7) if before else end + timedelta(seconds=5)
    why = "protection_unknown. Reconcile live positions first." if before else "signal_outside_entry_window"
    reason = f"refusing to open peer: {why}"
    sd = {"entry_finalization_state": "order_pending", "open_execution_failed": True,
          "open_execution_failure_reason": reason, "pending_entry": before, "sizing_submitted_units": 1}
    with db.get_db() as conn:
        conn.execute("""INSERT INTO trades(id,strategy,strategy_id,execution_type,asset,opened_at,closed_at,
                        status,direction,size,entry_price,pnl,signal_data,failure_reason)
                        VALUES ('peer','other','other','live','ETH',?,?,'FAILED','long',1,100,0,?,?)""",
                     (at.isoformat(), (at + timedelta(seconds=1)).isoformat(), json.dumps(sd), reason))
        original = [tuple(row) for row in conn.execute("SELECT * FROM trades ORDER BY id")]
        for suffix, ids in (("same", ["1"]), ("different", ["2"])):
            conn.execute("""INSERT INTO notifications(event_type,title,dedupe_key,metadata)
                            VALUES ('probation_cost_held','Old',?,?)""",
                         (f"probation_cost_held:{sid}:{suffix}", json.dumps({"strategy_id": sid, "trade_ids": ids})))

    result = costs.review_all_pending(notify=emit_notification)
    assert result["verified_trades"] == 1 and result["held_trades"] == 0
    assert costs.review_all_pending()["checked_strategies"] == 0
    with db.get_db() as conn:
        assert original == [tuple(row) for row in conn.execute("SELECT * FROM trades ORDER BY id")]
        assert [r[0] for r in conn.execute("SELECT status FROM notifications WHERE title='Old' ORDER BY id")] == [
            "acknowledged", "new",
        ]
        # Late evidence of submission must invalidate the saved receipt even without an acknowledgement.
        conn.execute("""INSERT INTO portfolio_strict_submissions
                        (trade_id,account_tag,client_id,submitted_ms,asset,side,units,price_limit,stop,reserved_usd)
                        VALUES ('peer','acct','client',1,'ETH','long','1','100','95','5')""")
    assert costs.review_all_pending()["held_trades"] == 1


def test_pool_cost_alert_replaces_legacy_notice_and_respects_ack(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import notifications

    sid, report = _seed_probation_strategy(monkeypatch)
    start = (_REVIEW + timedelta(hours=3)).replace(minute=5, second=4, microsecond=0)
    fills, funding = _add_netted_trade(
        sid, report, hour_id=1, start=start, end=start + timedelta(minutes=70), entry_oid=10, exit_oid=12,
    )
    monkeypatch.setattr(costs, "_account", lambda: (True, "a"))
    monkeypatch.setattr(costs, "_read_account", lambda *a: ([], []))
    monkeypatch.setattr(notifications, "_discord_configured", lambda: False)
    notify = notifications.emit_notification
    assert costs.review_all_pending(notify=notify)["held_trades"] == 1
    db.kv_set("forven:settings", {"live_allocator": "pool"})
    assert costs.review_all_pending(notify=notify)["held_trades"] == 1
    with db.get_db() as conn:
        old, new = conn.execute("SELECT * FROM notifications WHERE event_type LIKE '%cost_held' ORDER BY id")
        assert old["status"] == "acknowledged"
        assert new["event_type"] == "live_cost_held" and new["status"] == "stored"
        assert sid in new["title"] and "missing_fills" in new["summary"]
        assert "probation" not in (new["title"] + new["summary"] + new["source"]).lower()
    notifications.acknowledge_notifications([new["id"]])
    costs.review_all_pending(notify=notify)
    with db.get_db() as conn:
        assert conn.execute("SELECT status FROM notifications ORDER BY id DESC LIMIT 1").fetchone()[0] == "suppressed"
    monkeypatch.setattr(costs, "_read_account", lambda *a: (fills, []))
    assert costs.review_all_pending(notify=notify)["held_trades"] == 1
    with db.get_db() as conn:
        assert conn.execute("SELECT status FROM notifications ORDER BY id DESC LIMIT 1").fetchone()[0] == "stored"
    monkeypatch.setattr(costs, "_read_account", lambda *a: (fills, funding))
    assert costs.review_all_pending(notify=notify)["verified_trades"] == 1
    with db.get_db() as conn:
        assert conn.execute("SELECT status FROM notifications ORDER BY id DESC LIMIT 1").fetchone()[0] == "acknowledged"


def test_pool_review_keeps_graduated_costs_and_hides_legacy_size(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid, report = _seed_probation_strategy(monkeypatch, state="graduated")
    start = (_REVIEW + timedelta(hours=3)).replace(minute=5, second=4, microsecond=0)
    fills, funding = _add_netted_trade(
        sid, report, hour_id=1, start=start, end=start + timedelta(minutes=70), entry_oid=10, exit_oid=12,
    )
    monkeypatch.setattr(costs, "_account", lambda: (True, "a"))
    monkeypatch.setattr(costs, "_read_account", lambda *a: (fills, funding))
    assert costs.review_all_pending()["checked_strategies"] == 0
    db.kv_set("forven:settings", {"live_allocator": "pool"})
    before = probation.get_record(sid)
    report = probation.status(sid)
    assert report["record"]["size_pct"] is None
    assert report["record"]["in_probation"] is report["in_probation"] is False
    assert report["next_step"] is None
    assert costs.review_all_pending()["verified_trades"] == 1
    assert probation.get_record(sid) == before


def test_uncertain_or_conflicting_failed_entries_stay_in_book(forven_db: object) -> None:
    reason = "refusing to open peer: signal_outside_entry_window"
    sd = {"entry_finalization_state": "order_pending", "open_execution_failed": True,
          "open_execution_failure_reason": reason}
    row = {"id": "peer", "status": "FAILED", "execution_type": "live", "failure_reason": reason,
           "closed_at": _REVIEW.isoformat(), "signal_data": sd}
    with db.get_db() as conn:
        assert costs._unsent_entry(conn, row)
        for key, value in (("fill_entry_price", 100), ("fill_exit_price", 101), ("pnl_usd", 1),
                           ("status", "OPEN"), ("closed_at", None), ("failure_reason", "timeout")):
            assert not costs._unsent_entry(conn, {**row, key: value})
        for key, value in (("pending_open_reconcile", True), ("filled_size", 1), ("entry_exchange_order_id", 77),
                           ("entry_finalization_state", "reconcile_required"), ("open_execution_failed", False),
                           ("netting_account", "other"), ("fill_persistence_failed", True)):
            assert not costs._unsent_entry(conn, {**row, "signal_data": {**sd, key: value}})
        timeout = {**sd, "open_execution_failure_reason": "timeout"}
        assert not costs._unsent_entry(conn, {**row, "failure_reason": "timeout", "signal_data": timeout})


def test_scheduler_relabels_only_default_names_without_reseeding(forven_db: object) -> None:
    scheduler.seed_forven_jobs()
    with db.get_db() as conn:
        conn.execute("""UPDATE scheduler_jobs SET enabled=0, schedule_expr='7200000',
                        name='Probation Netted-Cost Verification' WHERE id='forven-probation-cost-verify'""")
        conn.execute("UPDATE scheduler_jobs SET name='My checks' WHERE id='forven-probation-watchdog'")
    scheduler.reconcile_forven_jobs()
    with db.get_db() as conn:
        assert tuple(conn.execute("""SELECT name,enabled,schedule_expr FROM scheduler_jobs
                                  WHERE id='forven-probation-cost-verify'""").fetchone()) == (
            "Live Netted-Cost Verification", 0, "7200000",
        )
        assert conn.execute("SELECT name FROM scheduler_jobs WHERE id='forven-probation-watchdog'").fetchone()[0] == "My checks"
