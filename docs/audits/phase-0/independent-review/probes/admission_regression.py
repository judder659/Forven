"""Review probes for shared-wallet admission, cost receipts, alerts and P&L.

Run only inside an isolated copy under tests/. The imported project fixtures
supply synthetic SQLite rows and passing *independent* strategy checks.
The gate, lifecycle transaction, cost reconciler and reporting code run as-is.
"""

from __future__ import annotations

import json
import socket
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, NoReturn

import pytest

from forven import (
    brain,
    db,
    live_netting,
    notifications,
    paper_policy,
    pipeline_activity,
    pipeline_explain,
    policy,
    probation,
)
from forven import probation_costs as costs
from forven.api_domains.analytics import get_strategy_performance
from forven.api_domains.trading import read_daily_pnl
from forven.api_domains.trading_journal import build_fills
from forven.exchange.risk import go_live_refusal
from forven.jobs.overnight_summary import _gather_trade_stats
from forven.portfolio import pool_access as access
from forven.portfolio.confirmation import acknowledge, scope_id
from forven.portfolio.execution import clean_receipt
from forven.portfolio.timeline import _save_first
from forven.robustness import engine
from tests.test_execution_hardening import setup_account
from tests.test_probation import _strategy, _trade
from tests.test_probation import admission_env as admission_env
from tests.test_probation_cost_verify_job import (
    _REVIEW,
    _add_netted_trade,
    _seed_probation_strategy,
)
from tests.test_probation_current_evidence import _strategy as seed_paper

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


@dataclass
class Paper:
    lots: list[str] = field(default_factory=list)
    holdouts: list[str] = field(default_factory=list)
    on_second_lot: Callable[[], None] | None = None

    def lot(self, sid: str) -> str:
        self.lots.append(sid)
        if len(self.lots) == 2 and self.on_second_lot:
            self.on_second_lot()
        return "0.001"

    def held_result(self, sid: str, settings: dict | None = None, *, check_budget: bool = True) -> dict:
        self.holdouts.append(sid)
        return {"state": "pass", "result_id": "existing-fake-result"}


def _pool() -> None:
    setup_account(eq=1000)
    db.kv_set(live_netting.SETTINGS_KV_KEY, {"live_netting_enabled": True})
    live_netting._invalidate_enabled()
    assert live_netting.enabled()


def _bind(monkeypatch: pytest.MonkeyPatch, timeframe: str) -> None:
    binding = {"result_id": "validated", "timeframe": timeframe, "trade_mode": "both", "engine_version": 14}
    monkeypatch.setattr("forven.strategies.execution_contract.execution_binding", lambda *a, **k: (binding, None))


@pytest.fixture
def paper(admission_env: dict, monkeypatch: pytest.MonkeyPatch) -> Iterator[Paper]:
    _pool()
    fake = Paper()
    monkeypatch.setattr("forven.exchange.risk.go_live_refusal", go_live_refusal)
    monkeypatch.setattr(engine, "holdout_state", fake.held_result)
    monkeypatch.setattr(policy, "holdout_gate_reason", engine.holdout_gate_reason)
    monkeypatch.setattr(access, "lot", fake.lot)
    monkeypatch.setattr(brain, "verify_backtest_exists_for_stage_transition", lambda *a: (True, "ok"))
    monkeypatch.setattr("forven.strategies.registry.runtime_unloadable_reason", lambda *a: None)
    _bind(monkeypatch, "4h")
    seed_paper()
    for i in range(5):
        _trade("S1", tid=f"t{i}", opened_days_ago=5 - i)
    paper_policy.save_paper_policy({"regular_days": 0})
    with db.get_db() as conn:
        conn.execute("""UPDATE trades SET net_pnl_pct=0.01, signal_data=json_set(signal_data,
             '$.funding_complete',json('true'), '$.entry_finalization_state','finalized_direct',
             '$.stop_loss_price',95,'$.kernel_requested_size_fraction',0.15)""")
    yield fake
    assert set(fake.holdouts) <= {"S1"}


def _stage() -> str:
    with db.get_db() as conn:
        return conn.execute("SELECT stage FROM strategies WHERE id='S1'").fetchone()[0]


def _start() -> None:
    try:
        probation.start("S1", actor="api", confirm="PROBATION")
    except probation.ProbationError:
        assert _stage() == "paper"


def test_stricter_policy_during_quote_invalidates_preflight(paper: Paper) -> None:
    before = probation.entry_check("S1")
    assert before["eligible"] and before["need_trades"] == 3
    observed = []

    def tighten() -> None:
        paper_policy.save_paper_policy({"regular_trades": 10})
        current = probation.entry_check("S1")
        observed.append((current["eligible"], current["confirmation"]["matched"], current["need_trades"]))

    paper.on_second_lot = tighten
    _start()
    assert observed == [(False, 5, 10)]
    assert _stage() == "paper", probation.entry_permission("S1")


@pytest.mark.parametrize(
    "defect", [{"entry_fee_usd": "pending"}, {"partial_close": True}, {"pending_close_reconcile": True}]
)
def test_ambiguous_paper_receipt_cannot_authorize_trial(paper: Paper, defect: dict) -> None:
    with db.get_db() as conn:
        conn.execute(
            "UPDATE trades SET signal_data=json_patch(signal_data,?) WHERE id='t4'", (json.dumps(defect),)
        )
    assert get_strategy_performance()[0]["measurement_status"] == "partial"
    report = probation.entry_check("S1")
    _start()
    assert (_stage(), report["eligible"], report["unresolved_trades"]) == ("paper", False, 1)


@pytest.mark.parametrize("defect", [{"close_incomplete": True}, {"entry_fee_usd": "pending"}])
def test_unresolved_paper_cannot_request_a_protected_run(
    paper: Paper,
    monkeypatch: pytest.MonkeyPatch,
    defect: dict,
) -> None:
    # Nothing is launched. This fake only records an attempted submission.
    requested: list[str] = []

    def record(sid: str) -> dict:
        requested.append(sid)
        return {"state": "running"}

    monkeypatch.setattr(engine, "holdout_state", lambda *args, **kw: {"state": "missing"})
    monkeypatch.setattr(engine, "ensure_holdout", record)
    with db.get_db() as conn:
        conn.execute(
            "UPDATE trades SET signal_data=json_patch(signal_data,?) WHERE id='t4'", (json.dumps(defect),)
        )
    _start()
    assert _stage() == "paper"
    assert requested == []


@pytest.mark.parametrize("problem", ["missing_stop", "small_balance"])
def test_no_permitted_size_cannot_report_ready_for_first_live_check(
    paper: Paper,
    monkeypatch: pytest.MonkeyPatch,
    problem: str,
) -> None:
    if problem == "missing_stop":
        with db.get_db() as conn:
            conn.execute("UPDATE trades SET signal_data=json_remove(signal_data,'$.stop_loss_price')")
    else:
        setup_account(eq=20)
    alerts: list[tuple[str, str]] = []

    def record(sid: str, title: str, summary: str, **kw: Any) -> None:
        alerts.append((sid, title))

    monkeypatch.setattr(probation, "_notify", record)
    report = probation.entry_check("S1")
    view = pipeline_explain.explain_strategy("S1")["strategy"]
    out: dict[str, list[str]] = {"started": [], "ready": []}
    probation.refresh_paper_candidates(out)
    assert not paper.lots
    with pytest.raises(probation.ProbationError, match="Execution size"):
        probation.start("S1", actor="api", confirm="PROBATION")
    assert _stage() == "paper"
    actual = (report["eligible"], view["promotable"], out["ready"], alerts)
    assert actual == (False, False, [], []), (actual, view["gate_reason"])


@pytest.mark.parametrize(("fraction", "tier"), [(0.15, 50.0), (0.10, 75.0)])
def test_all_permitted_trial_tiers_remain_visible(paper: Paper, fraction: float, tier: float) -> None:
    with db.get_db() as conn:
        conn.execute(
            "UPDATE trades SET signal_data=json_set(signal_data,'$.kernel_requested_size_fraction',?)", (fraction,)
        )
    probation.start("S1", actor="api", confirm="PROBATION")
    assert probation.entry_permission("S1")[1] == tier / 100
    with db.get_db() as conn:
        row = pipeline_activity.active_rows(conn)[0]
    view, block = pipeline_explain._probation_live("S1")
    assert block is None
    assert (row["pipeline_stage"], (view or {}).get("size_pct")) == ("probation", tier)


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


def _alerts() -> list[str]:
    with db.get_db() as conn:
        return [
            r[0]
            for r in conn.execute("SELECT status FROM notifications WHERE event_type='live_cost_held' ORDER BY id")
        ]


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


@pytest.fixture
def trial(forven_db: object, monkeypatch: pytest.MonkeyPatch) -> Ledger:
    """An admitted ETH trial with a $20 fill and an independently recorded acknowledgement."""
    _pool()
    live_netting._ensure_schema()
    _bind(monkeypatch, "1h")
    monkeypatch.setattr(probation, "backtest_returns", lambda *a, **k: ([0.002, -0.001, 0.002] * 40, {}))
    _strategy(stage="paper", days_in_stage=14)
    _trade("S1", tid="paper", opened_days_ago=11)
    at = (_REVIEW - timedelta(days=5)).isoformat()
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE strategies SET symbol='ETH/USDT',timeframe='1h' WHERE id='S1'")
        conn.execute("""UPDATE trades SET asset='ETH',timeframe='1h',net_pnl_pct=0.01,
            signal_data=json_set(signal_data,'$.funding_complete',json('true'),
                  '$.entry_finalization_state','finalized_direct','$.stop_loss_price',95,
                  '$.kernel_requested_size_fraction',0.20) WHERE id='paper'""")
        quote = access.offer(conn, "S1", "0.001")
        assert quote["recommended_tier_pct"] == 50 and quote["normal_notional_usd"] == 40
        conn.execute(
            "UPDATE strategies SET stage='live_graduated',status='live_graduated',stage_changed_at=?", (at,)
        )
        probation.record_admission(conn, "S1", actor="api", entered_at=at, size=50, bypassed=[], probation=True)
        conn.execute(
            """INSERT INTO strategy_events(strategy_id,from_state,to_state,actor,created_at)
                     VALUES('S1','paper','live_graduated','api',?)""",
            (at,),
        )
        access.register(conn, "S1", quote, at, "api", "fake-passing-review")
    assert probation.entry_permission("S1")[1] == 0.5
    ledger = _ledger(monkeypatch, "S1", "validated")
    for fill in ledger.fills:
        fill.update(sz="0.2", fee="0.008")
    ledger.funding[0]["delta"].update(szi="0.2", usdc="-0.04")
    db.kv_set(
        "forven:live_netting:last_sweep",
        dict(
            network="mainnet",
            account="a",
            at=time.time(),
            positions={},
            resting_stops={},
            mismatched=False,
            confirmed=False,
            disaster_fired=False,
        ),
    )
    sent = int(START.timestamp() * 1000)
    with db.get_db_immediate() as conn:
        conn.execute("""UPDATE trades SET size=0.2,leverage=1,pnl_usd=0.2,pnl_pct=0.01,fees_pct=0.0006,
              net_pnl_pct=0.0094,status='OPEN',signal_data=json_set(signal_data,'$.portfolio_decision_id','D',
              '$.sizing_loss_at_stop_usd',1,'$.close_reason','signal','$.stop_loss_price',95)
              WHERE id='1'""")
        conn.execute(
            """INSERT INTO portfolio_strict_preflights
                    VALUES('1','attempt','terms',1,1,?,?,'0.2','100','100','95','1')""",
            (sent - 200, sent - 100),
        )
        conn.execute("INSERT INTO portfolio_strict_intents VALUES('event','1',NULL)")
        conn.execute(
            """INSERT INTO portfolio_strict_context
                    VALUES('1',?,'acct','scanner','S1','ETH','long','main',1,'D',?)""",
            (scope_id("verified"), sent),
        )
        conn.execute(
            """INSERT INTO portfolio_strict_submissions
                    VALUES('1','acct','cid','D',?,'ETH','long','0.2','100','95','1')""",
            (sent,),
        )
        assert acknowledge(
            conn,
            trade_id="1",
            attempt="attempt",
            client_id="cid",
            venue_id="10",
            stop_id=None,
            target_id=None,
            received_ms=sent + 300,
            evidence={"fill_price": "100", "filled_units": "0.2", "submitted_ms": sent},
        )
        _save_first(conn, "1", "disaster_stop", sent + 1200)
        conn.execute("UPDATE trades SET status='CLOSED' WHERE id='1'")
    assert costs.review_all_pending()["verified_trades"] == 1
    assert ledger.live()["cost_reviews_verified"] == 1
    assert probation.entry_permission("S1")[1] == 0
    return ledger


def test_strict_ack_must_match_the_order_that_was_costed(trial: Ledger) -> None:
    # Simulate a correction to the closed trade's venue ID and re-read its fills.
    # The strict acknowledgement remains the original order 10 throughout.
    with db.get_db_immediate() as conn:
        conn.execute("""UPDATE trades SET signal_data=json_set(signal_data,'$.entry_exchange_order_id','999')
                        WHERE id='1'""")
    trial.fills[0].update(oid=999, tid=1199)
    assert costs.review_all_pending()["verified_trades"] == 1
    assert not access.settle(trial.sid, operator="api"), probation.entry_permission(trial.sid)


@pytest.mark.parametrize("corrected", [False, True])
def test_verified_permission_requires_current_receipts(trial: Ledger, corrected: bool) -> None:
    assert access.settle(trial.sid, operator="api")
    assert probation.entry_permission(trial.sid) == (None, 1, None)
    if corrected:
        with db.get_db_immediate() as conn:
            conn.execute("UPDATE trades SET fill_exit_price=81 WHERE id='1'")
    live = trial.live()
    assert live["unresolved_trades"] == int(corrected)
    assert live["cost_reviews_verified"] == int(not corrected)
    block, fraction, _ = probation.entry_permission(trial.sid)
    assert (bool(block), fraction) == (corrected, 0 if corrected else 1)
