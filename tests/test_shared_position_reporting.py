"""A shared position requires a current account receipt in every report."""

from __future__ import annotations

import json
import socket
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, NoReturn

import pytest

from forven import (
    db,
    live_netting,
    notifications,
    policy,
    probation,
)
from forven import probation_costs as costs
from forven.api_domains.analytics import get_strategy_performance
from forven.api_domains.trading import read_daily_pnl
from forven.api_domains.trading_journal import build_fills
from forven.jobs.overnight_summary import _gather_trade_stats
from forven.portfolio import pool_access as access
from forven.portfolio.execution import clean_receipt
from forven.robustness import engine
from forven.strategy_lifecycle import get_strategy_container, strategy_execution_growth
from tests.test_execution_hardening import setup_account
from tests.test_probation_cost_verify_job import (
    _REVIEW,
    _add_netted_trade,
    _seed_probation_strategy,
)

pytestmark = [pytest.mark.dsr_gate_default, pytest.mark.gate_plan_defaults]
START = (_REVIEW + timedelta(hours=3)).replace(minute=5, second=4, microsecond=0)
Rows = list[dict[str, Any]]


def _deny(*args: Any, **kwargs: Any) -> NoReturn:
    pytest.fail("Unexpected network, venue or protected-test request")


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    for target, attr in (
        (socket.socket, "connect"),
        (socket.socket, "connect_ex"),
        (socket.socket, "sendto"),
        (socket, "create_connection"),
        (socket, "getaddrinfo"),
        (costs, "_read_account"),
        (costs, "_market_funding"),
        (access, "lot"),
        (policy, "holdout_gate_reason"),
        (engine, "ensure_holdout"),
    ):
        monkeypatch.setattr(target, attr, _deny)
    monkeypatch.setattr(notifications, "_discord_configured", lambda: False)
    monkeypatch.setattr(costs, "_account", lambda: (False, "a"))
    monkeypatch.setattr(live_netting, "_stop_account", lambda *args: "a")


def _pool() -> None:
    setup_account(eq=1000)
    db.kv_set(live_netting.SETTINGS_KV_KEY, {"live_netting_enabled": True})
    live_netting._invalidate_enabled()
    assert live_netting.enabled()


@dataclass
class Ledger:
    sid: str
    fills: Rows
    funding: Rows
    reads: list[tuple[bool, str, datetime, datetime]] = field(default_factory=list)
    on_read: Callable[[], None] | None = None

    def read(self, network: bool, account: str, first: datetime, last: datetime) -> tuple[Rows, Rows]:
        self.reads.append((network, account, first, last))
        assert not network and account == "a"
        if self.on_read:
            self.on_read()
        return self.fills, self.funding

    def live(self) -> dict:
        return probation.live_record(self.sid, probation.get_record(self.sid))


def _ledger(monkeypatch: pytest.MonkeyPatch, sid: str, result_id: str) -> Ledger:
    fills, funding = _add_netted_trade(
        sid, result_id, hour_id=1, start=START, end=START + timedelta(minutes=70), entry_oid=10, exit_oid=12
    )
    ledger = Ledger(sid, fills, funding)
    monkeypatch.setattr(costs, "_read_account", ledger.read)
    return ledger


@pytest.fixture
def netted(forven_db: object, monkeypatch: pytest.MonkeyPatch) -> Ledger:
    sid, report = _seed_probation_strategy(monkeypatch, state="graduated")
    _pool()
    return _ledger(monkeypatch, sid, report)


@pytest.mark.parametrize("verified", [False, True])
def test_modeled_win_does_not_override_actual_net_or_missing_fee(netted: Ledger, verified: bool) -> None:
    from forven.trade_state import _notify_live_trade_closed

    if verified:
        netted.funding[0]["delta"]["usdc"] = "-1.20"
    else:
        netted.fills[0].pop("fee")
    result = costs.review_all_pending()
    assert result["verified_trades" if verified else "held_trades"] == 1
    live = netted.live()
    expected = pytest.approx(-0.28) if verified else None
    assert live["live_net_usd"] == expected
    strategy = get_strategy_performance()[0]
    amounts = {
        "strategy": strategy["net_pnl_usd"],
        "daily": read_daily_pnl(month=START.strftime("%Y-%m"), execution_type="live")["summary"]["net_pnl"],
        "overnight": _gather_trade_stats(START.isoformat())["total_pnl_usd"],
        "journal": build_fills("live")["fills"][0]["net_pnl_usd"],
    }
    assert (amounts, strategy["wins"]) == (dict.fromkeys(amounts, expected), 0)
    assert strategy["losses"] == int(verified)
    assert strategy["funding_usd"] == (1.20 if verified else None)
    assert strategy["fees_usd"] == (pytest.approx(0.08) if verified else None)
    detail, = get_strategy_container(netted.sid)["execution"]["trades"]
    growth, = strategy_execution_growth(netted.sid)["trades"]
    for row in (db.get_recent_trades()[0], db.get_session_trades()[0], detail, growth):
        assert row["net_pnl_usd"] == expected
        assert row["measurement_status"] == ("complete" if verified else "unavailable")
    # Entry margin was $50. Keep the model for inspection, even when its sign is wrong.
    assert detail["net_pnl_pct"] == pytest.approx(0.0188)
    assert detail["fees_pct"] == pytest.approx(0.0012)
    assert detail["measured_return"] == growth["measured_return"] == (pytest.approx(-0.0056) if verified else None)
    assert detail["return_basis"] == growth["return_basis"] == ("margin" if verified else None)
    assert detail["measured_fee_fraction"] == (pytest.approx(0.0016) if verified else None)
    assert detail["measured_funding_fraction"] == (pytest.approx(0.024) if verified else None)
    with db.get_db() as conn:
        trade = dict(conn.execute("SELECT * FROM trades WHERE execution_type='live'").fetchone())
    _notify_live_trade_closed(
        trade, close_reason="kernel_exit", closed_at=trade["closed_at"],
        exit_price=101, incomplete=False,
    )
    note, = (n for n in notifications.list_notifications(limit=50) if n["event_type"] == "trade_closed")
    assert ("-$0.28 net (LOSS)" if verified else "net unavailable") in note["summary"]
    assert "WIN" not in note["body"] and "0.94" not in note["body"]
    assert len(netted.reads) == 1


@pytest.mark.parametrize("payment", [1.0, 0.0, -0.25])
def test_strategy_return_preserves_flat_net_zero_fees_and_funding_credits(netted: Ledger, payment: float) -> None:
    for fill in netted.fills:
        fill["fee"] = "0"
    netted.funding[0]["delta"].update(usdc=str(-payment), fundingRate=str(payment / 100))
    assert costs.review_all_pending()["verified_trades"] == 1
    detail, = get_strategy_container(netted.sid)["execution"]["trades"]
    assert detail["measured_return"] == pytest.approx((1 - payment) / 50)
    assert detail["measured_fee_fraction"] == 0
    assert detail["measured_funding_fraction"] == pytest.approx(payment / 50)


@pytest.mark.parametrize("change", ["corrected", "other_wallet", "bad_checksum", "lost_peer_confirmation"])
def test_subsequent_reports_revalidate_receipts(
    netted: Ledger, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    assert costs.review_all_pending()["verified_trades"] == 1
    assert get_strategy_performance()[0]["wins"] == 1
    if change == "other_wallet":
        monkeypatch.setattr(costs, "_account", lambda: (False, "other"))
    elif change == "bad_checksum":
        receipts = db.kv_get(costs._KEY + netted.sid)
        receipts["1"]["costs"]["net_usd"] = 500
        db.kv_set(costs._KEY + netted.sid, receipts)
    elif change == "corrected":
        with db.get_db_immediate() as conn:
            conn.execute("UPDATE trades SET fees_pct=0.004 WHERE id='1'")
    else:
        with db.get_db_immediate() as conn:
            conn.execute(
                """INSERT INTO trades(id, strategy, strategy_id, execution_type, asset, opened_at,
                                      status, direction, size, entry_price)
                     VALUES ('peer', 'other', 'other', 'live', 'ETH', ?, 'OPEN', 'long', 1, 100)""",
                (START.isoformat(),),
            )
    rows = {r["strategy_id"]: r for r in get_strategy_performance()}
    assert rows[netted.sid]["wins"] == 0
    assert rows[netted.sid]["net_pnl_usd"] is None
    detail, = get_strategy_container(netted.sid)["execution"]["trades"]
    assert detail["measured_return"] is detail["return_basis"] is None
    assert detail["measured_fee_fraction"] is detail["measured_funding_fraction"] is None
    assert len(netted.reads) == 1


def _alerts() -> list[str]:
    with db.get_db() as conn:
        return [
            r[0]
            for r in conn.execute("SELECT status FROM notifications WHERE event_type='live_cost_held' ORDER BY id")
        ]


def test_cost_index_preserves_peer_order_and_inclusive_lag_boundaries() -> None:
    def row(i: int, first: int, last: int | None) -> dict:
        return {
            "id": str(i),
            "opened_at": (START + timedelta(seconds=first)).isoformat(),
            "closed_at": (START + timedelta(seconds=last)).isoformat() if last is not None else None,
            "signal_data": "{}",
        }

    history = [row(i, i * 600, i * 600 + 60) for i in range(1, 3001)]
    trade = history[1499]
    t = 1500 * 600
    peers = [
        row(3001, t - 600, t - 120), row(3002, t - 600, t - 121),
        row(3003, t + 180, None), row(3004, t + 181, None),
        {**row(3005, 0, 0), "opened_at": None, "closed_at": "bad"},
        row(3006, t - 2000, t + 30),
    ]
    original = [*peers, *reversed(history)]
    candidates = costs._CostBook(original).candidates(trade)
    assert len(candidates) < 12
    actual = costs._overlap(trade, candidates, "a")
    assert actual == costs._overlap(trade, original, "a")
    assert [r["id"] for r in actual] == ["3001", "3003", "3005", "3006", "1500"]


def test_auto_resolution_does_not_silence_a_new_hold(netted: Ledger) -> None:
    notify = notifications.emit_notification
    fee = netted.fills[0].pop("fee")
    assert costs.review_all_pending(notify=notify)["held_trades"] == 1
    assert _alerts() == ["stored"]
    netted.fills[0]["fee"] = fee
    assert costs.review_all_pending(notify=notify)["verified_trades"] == 1
    assert _alerts() == ["acknowledged"]
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE trades SET fees_pct=0.004 WHERE id='1'")
    netted.fills[0].pop("fee")
    assert costs.review_all_pending(notify=notify)["held_trades"] == 1
    assert len(netted.reads) == 3
    assert _alerts()[-1] == "stored"


def test_operator_acknowledgement_still_silences_retries(netted: Ledger) -> None:
    netted.fills[0].pop("fee")
    notify = notifications.emit_notification
    assert costs.review_all_pending(notify=notify)["held_trades"] == 1
    with db.get_db() as conn:
        nid = conn.execute("SELECT id FROM notifications WHERE event_type='live_cost_held'").fetchone()[0]
    notifications.acknowledge_notifications([nid])
    assert costs.review_all_pending(notify=notify)["held_trades"] == 1
    assert _alerts() == ["acknowledged", "suppressed"]


@pytest.mark.parametrize("missing_fee", [False, True])
def test_demoting_during_read_invalidates_a_sweep(netted: Ledger, missing_fee: bool) -> None:
    def demote() -> None:
        with db.get_db_immediate() as conn:
            conn.execute("UPDATE strategy_probation SET state='demoting' WHERE strategy_id=?", (netted.sid,))

    if missing_fee:
        netted.fills[0].pop("fee")
    netted.on_read = demote
    result = costs.review_all_pending(notify=notifications.emit_notification)
    assert len(netted.reads) == 1
    assert (result["skipped_stale"], result["held_trades"], _alerts()) == (1, 0, [])


@pytest.mark.parametrize(
    "late",
    [
        {"filled_size": 1},
        {"sizing_filled_units": 1},
        {"portfolio_execution": clean_receipt({"submitted_ms": 1, "filled_units": "1", "fill_price": "100"})},
        {"exchange_stop_order_id": "11"},
        {"recovery_open_order_ids": ["11"]},
    ],
)
def test_late_fill_or_order_evidence_invalidates_local_refusal(netted: Ledger, late: dict) -> None:
    reason = "refusing to open peer: signal_outside_entry_window"
    signal = {
        "entry_finalization_state": "order_pending",
        "open_execution_failed": True,
        "open_execution_failure_reason": reason,
        "pending_entry": False,
        "sizing_submitted_units": 1,
    }
    at = START - timedelta(seconds=7)
    with db.get_db() as conn:
        conn.execute(
            """INSERT INTO trades(id,strategy,strategy_id,execution_type,asset,opened_at,closed_at,
                      status,direction,size,entry_price,pnl,signal_data,failure_reason)
                      VALUES ('peer','other','other','live','ETH',?,?,'FAILED','long',1,100,0,?,?)""",
            (at.isoformat(), (at + timedelta(seconds=1)).isoformat(), json.dumps(signal), reason),
        )
    assert costs.review_all_pending()["verified_trades"] == 1
    assert costs.review_all_pending()["checked_strategies"] == 0
    with db.get_db_immediate() as conn:
        conn.execute(
            "UPDATE trades SET signal_data=json_patch(signal_data,?) WHERE id='peer'", (json.dumps(late),)
        )
    result = costs.review_all_pending()
    assert (result["held_trades"], netted.live()["cost_reviews_verified"]) == (1, 0)
