"""Shared-capital first-live review and authority. All market and wallet data are synthetic."""

from __future__ import annotations

import json
import socket
import time
from datetime import timedelta
from typing import Any, NoReturn
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from forven import brain, db, live_netting, paper_policy, pipeline_activity, pipeline_explain, policy, probation, scanner
from forven import probation_costs as costs
from forven.api_domains.analytics import get_strategy_performance
from forven.exchange import hyperliquid
from forven.exchange.risk import go_live_refusal as real_go_live_refusal
from forven.portfolio import paper_windows
from forven.portfolio import pool_access as access
from forven.portfolio.confirmation import acknowledge, scope_id
from forven.portfolio.pool_access import lot as cached_lot
from forven.portfolio.timeline import _save_first
from forven.robustness import engine
from forven.routers import probation as routes
from forven.strategies.paper_reconcile import ReconcileAction
from tests.test_execution_hardening import seed, setup_account
from tests.test_portfolio_order_bounds import venue as venue
from tests.test_probation import _strategy, _trade
from tests.test_probation import admission_env as admission_env
from tests.test_probation_cost_verify_job import _REVIEW, _add_netted_trade

pytestmark = [pytest.mark.dsr_gate_default, pytest.mark.gate_plan_defaults]


def _deny(*args: Any, **kwargs: Any) -> NoReturn:
    pytest.fail("Admission must not contact a venue, provider or protected runner")


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    for attr in ("connect", "connect_ex", "sendto"):
        monkeypatch.setattr(socket.socket, attr, _deny)
    monkeypatch.setattr(socket, "create_connection", _deny)
    monkeypatch.setattr(socket, "getaddrinfo", _deny)
    monkeypatch.setattr(hyperliquid, "_get_sz_decimals", _deny)
    monkeypatch.setattr(costs, "_read_account", _deny)
    monkeypatch.setattr(costs, "_market_funding", _deny)
    monkeypatch.setattr(engine, "ensure_holdout", _deny)


@pytest.fixture
def paper(admission_env: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    setup_account(1000)
    _strategy()
    for index in range(5):
        _trade("S1", tid=f"t{index}", opened_days_ago=5 - index)
    with db.get_db() as conn:
        conn.execute("""UPDATE trades SET net_pnl_pct=0.01, signal_data=json_set(signal_data,
            '$.entry_finalization_state','finalized_direct','$.stop_loss_price',95,
            '$.funding_complete',json('true'),'$.kernel_requested_size_fraction',0.1)""")
        conn.execute("""INSERT INTO backtest_results(result_id,strategy_id,created_at)
            SELECT 'validated',id,stage_changed_at FROM strategies WHERE id='S1'""")
    monkeypatch.setattr(paper_windows, "monitored_days", lambda *a: 10)
    monkeypatch.setattr(brain, "verify_backtest_exists_for_stage_transition", lambda *a: (True, "ok"))
    monkeypatch.setattr("forven.strategies.registry.runtime_unloadable_reason", lambda *a: None)
    monkeypatch.setattr(access, "lot", lambda sid: "0.001")


def _reviewed() -> routes.ProbationStartBody:
    entry = routes.read_strategy_probation("S1")["entry"]
    assert entry["eligible"], entry["failing"]
    offer = routes.read_strategy_trial_fit("S1")
    assert entry["trial_offer"]["terms"] == offer["terms"]
    return routes.ProbationStartBody(confirm="PROBATION", terms=offer["terms"], evidence_version=entry["version"])


def _refused(body: routes.ProbationStartBody) -> None:
    with pytest.raises(HTTPException) as exc:
        routes.start_strategy_probation("S1", body)
    assert exc.value.status_code in (400, 409)
    assert probation._strategy_row("S1")["stage"] == "paper"
    assert not probation.get_record("S1")
    assert not db.kv_get(access.APPROVALS)
    assert not db.kv_get(access.TRIALS)


@pytest.mark.parametrize("halt", ["stop", "kill", "daily", "undated", "recovery", "expired", "clear"])
def test_shared_trial_rechecks_the_active_halt_before_starting(
    paper: None, monkeypatch: pytest.MonkeyPatch, halt: str,
) -> None:
    from datetime import timedelta

    from forven import system_pause
    from forven.exchange import risk

    monkeypatch.setattr(risk, "go_live_refusal", real_go_live_refusal)
    db.kv_set(live_netting.SETTINGS_KV_KEY, {"live_netting_enabled": True})
    live_netting._invalidate_enabled()
    body = _reviewed()
    if halt == "stop":
        system_pause.set_system_paused(True)
    elif halt == "kill":
        db.kv_set("risk_state", {"kill_switch_active": True})
    elif halt == "recovery":
        db.kv_set("daemon_state", {**db.kv_get("daemon_state"), "recovery_active": True})
    elif halt in ("daily", "expired", "undated"):
        day = risk.get_today() - timedelta(days=int(halt == "expired"))
        db.kv_set("risk_state", {"daily_loss_halt": True,
                                  "daily_loss_halt_date": None if halt == "undated" else day.isoformat()})
    allowed = halt in ("clear", "expired")
    assert risk.is_trading_allowed()[0] is allowed
    assert probation.entry_check("S1")["eligible"] is allowed
    if allowed:
        assert routes.start_strategy_probation("S1", body)["stage"] == "live_graduated"
    else:
        _refused(body)


@pytest.mark.parametrize(("balance", "fraction", "tier"), [
    (3000, 0.1, 25), (1000, 0.15, 50), (1000, 0.1, 75), (1000, 0.1, 68.5),
])
def test_reviewed_tier_is_registered_and_reported(paper: None, balance: int, fraction: float, tier: float) -> None:
    setup_account(balance)
    if tier == 68.5:
        paper_policy.save_paper_policy({"trial_tiers_pct": [tier]})
    with db.get_db() as conn:
        conn.execute("UPDATE trades SET signal_data=json_set(signal_data,'$.kernel_requested_size_fraction',?)",
                     (fraction,))
    body = _reviewed()
    started = routes.start_strategy_probation("S1", body)
    assert started["stage"] == "live_graduated"
    trial = started["first_live_trial"]
    assert trial["offer"]["terms"] == body.terms and trial["tier_pct"] == tier
    assert db.kv_get(access.APPROVALS)["S1"]["proof"] == body.evidence_version
    assert probation.entry_permission("S1")[1] == tier / 100
    with db.get_db() as conn:
        assert pipeline_activity.active_rows(conn)[0]["pipeline_stage"] == "probation"
    view, block = pipeline_explain._probation_live("S1")
    assert not block and view and view["size_pct"] == tier
    assert probation.stage_badges()["S1"]["size_pct"] == tier


def test_custom_tiers_cannot_round_to_normal_size(paper: None) -> None:
    setup_account(250)
    pol = paper_policy.save_paper_policy({"trial_tiers_pct": [0.001, 75, 99.999]})
    assert pol["trial_tiers_pct"] == [75]
    assert not probation.entry_check("S1")["eligible"]
    with db.get_db() as conn, pytest.raises(ValueError):
        access.authorize(conn, "S1", {"fit": "trial_fits", "recommended_tier_pct": 100})


def test_read_only_sizing_uses_only_fresh_metadata_for_the_current_account_network(
    paper: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(access, "lot", cached_lot)
    main = hyperliquid.constants.MAINNET_API_URL.rstrip("/")
    test = hyperliquid.constants.TESTNET_API_URL.rstrip("/")
    at = {test: time.monotonic(), main: time.monotonic() - hyperliquid._SZ_DECIMALS_MAX_AGE_SECONDS}
    monkeypatch.setattr(hyperliquid, "_SZ_DECIMALS_AT", at)
    monkeypatch.setattr(hyperliquid, "_SZ_DECIMALS_CACHE", {test: {"BTC": 2}, main: {"BTC": 3}})
    monkeypatch.setattr(policy, "holdout_gate_reason", _read_existing_only)
    assert probation.entry_check("S1")["failing"][0]["code"] == "market_lot_unavailable"
    at[main] = time.monotonic()
    ready = probation.entry_check("S1")
    assert ready["eligible"] and ready["trial_offer"]["step"] == "0.001"


def test_only_a_bound_manual_submission_can_reach_protected_work(
    paper: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    submitted: list[str] = []

    def record(sid: str, *, submit: bool = False, stage: str) -> tuple[str, str] | None:
        if submit:
            submitted.append(sid)
            return "Checking a held-back result", "holdout_pending"
        return None

    monkeypatch.setattr(policy, "holdout_gate_reason", record)
    reviewed = _reviewed()
    _refused(routes.ProbationStartBody(confirm="PROBATION"))
    assert not submitted
    _refused(reviewed)
    assert submitted == ["S1"]


@pytest.mark.parametrize("change", [
    "phrase_only", "missing_review", "wrong_terms", "wrong_review", "wallet", "equity", "share",
    "same_tier_limit", "allocator", "paper_trade", "strategy_version", "tighter_policy", "shorter_history",
])
def test_manual_confirmation_never_substitutes_another_offer(
    paper: None, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    setup_account(3000)
    body = _reviewed()
    if change == "phrase_only":
        body = routes.ProbationStartBody(confirm="PROBATION", bypass=True)
    elif change == "missing_review":
        body.evidence_version = None
    elif change == "wrong_terms":
        body.terms = "unrelated"
    elif change == "wrong_review":
        body.evidence_version = "unrelated"
    elif change == "wallet":
        state = db.kv_get("daemon_state")
        state["exchange_account"]["account_scope"] = state["last_reconcile_scope"] = "replacement"
        db.kv_set("daemon_state", state)
    elif change == "equity":
        setup_account(3001)
    elif change == "share":
        db.kv_set("forven:settings", {"live_allocator": "pool", "live_pool_sizing_share_pct": 7})
        assert routes.read_strategy_trial_fit("S1")["recommended_tier_pct"] == 75
    elif change == "same_tier_limit":
        db.kv_set("forven:settings", {"live_allocator": "pool", "live_pool_min_order_usd": 13})
        revised = routes.read_strategy_trial_fit("S1")
        assert revised["recommended_tier_pct"] == 25 and revised["terms"] != body.terms
    elif change == "allocator":
        db.kv_set("forven:settings", {"live_allocator": "slots"})
    elif change == "paper_trade":
        with db.get_db() as conn:
            conn.execute("UPDATE trades SET net_pnl_pct=0.02 WHERE id='t0'")
        assert routes.read_strategy_trial_fit("S1")["terms"] == body.terms
    elif change == "strategy_version":
        with db.get_db() as conn:
            conn.execute("UPDATE strategies SET params='{\"new\":1}'")
    elif change == "tighter_policy":
        paper_policy.save_paper_policy({"regular_trades": 4})
    else:
        monkeypatch.setattr(paper_windows, "monitored_days", lambda *a: 8)
    monkeypatch.setattr(policy, "holdout_gate_reason", _read_existing_only)
    _refused(body)


def _read_existing_only(strategy_id: str, *, submit: bool, stage: str) -> None:
    if strategy_id != "S1" or stage != "live" or submit:
        pytest.fail("Unexpected request for a held-back test")


def test_scanner_paper_closes_support_only_the_recorded_return(
    paper: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(scanner, "register", lambda *a, **kw: None)
    with db.get_db() as conn:
        conn.execute("DELETE FROM trades")
    contract = {"result_id": "validated", "timeframe": "4h", "trade_mode": "both",
                "fee_bps": 3.2, "slippage_bps": 1.1, "include_funding": False, "engine_version": 14}
    monkeypatch.setattr("forven.strategies.execution_contract.execution_binding", lambda *a, **kw: (contract, None))
    strat = {"asset": "BTC", "timeframe": "4h", "execution_contract": contract}
    for index in range(5):
        opened = probation._now() - timedelta(days=5 - index)
        action = ReconcileAction("open", "long", opened.isoformat(), position={
            "entry_price": 100, "stop_price": 95, "size_fraction": 0.1,
        })
        assert scanner._kernel_open_paper_trade("S1", strat, action, sizing_equity=1000, leverage=1)
        with db.get_db() as conn:
            row = dict(conn.execute("SELECT * FROM trades WHERE status='OPEN'").fetchone())
        trade = {"exit_price": 101.012233, "exit_time": (opened + timedelta(hours=4)).isoformat()}
        assert scanner._kernel_close_recorded("S1", strat, row, trade, "long")
    body = _reviewed()
    with db.get_db() as conn:
        signal = conn.execute("SELECT signal_data FROM trades WHERE id=?", (row["id"],)).fetchone()[0]
        conn.execute("UPDATE trades SET net_pnl_pct=0.02 WHERE id=?", (row["id"],))
    assert not probation.entry_check("S1")["eligible"]
    with db.get_db() as conn:
        conn.execute("UPDATE trades SET net_pnl_pct=pnl_pct WHERE id=?", (row["id"],))
        conn.execute("UPDATE trades SET signal_data=json_set(signal_data,'$.total_fees_usd',42) WHERE id=?",
                     (row["id"],))
    assert not probation.entry_check("S1")["eligible"]
    with db.get_db() as conn:
        conn.execute("UPDATE trades SET signal_data=? WHERE id=?", (signal, row["id"]))
        conn.execute("""UPDATE trades SET signal_data=json_set(signal_data,
            '$.execution_assumptions.include_funding',json('true')) WHERE id=?""", (row["id"],))
    assert not probation.entry_check("S1")["eligible"]
    with db.get_db() as conn:
        conn.execute("UPDATE trades SET signal_data=? WHERE id=?", (signal, row["id"]))
    routes.start_strategy_probation("S1", body)
    assert probation.entry_permission("S1")[1] == 0.75


@pytest.mark.parametrize("correction", [
    "execution_type='paper_simulation'", "source='bot:other'", "pnl_usd=-100",
    "signal_data=json_set(signal_data,'$.partial_of','another-lot')",
    "signal_data=json_set(signal_data,'$.entry_finalization_state','pending_reconciliation')",
])
def test_unowned_or_inconsistent_paper_evidence_cannot_request_a_trial(
    paper: None, monkeypatch: pytest.MonkeyPatch, correction: str,
) -> None:
    with db.get_db() as conn:
        conn.execute(f"UPDATE trades SET {correction} WHERE id!='t4'")
    monkeypatch.setattr(policy, "holdout_gate_reason", _read_existing_only)
    probation.set_automation({"auto_entry": True}, actor="api", confirm="PROBATION")
    report = probation.entry_check("S1", submit_holdout_when_clear=True)
    assert report["confirmation"]["matched"] == 1
    assert not report["eligible"] and not report["holdout_submitted"]


@pytest.mark.parametrize("correction", [
    "UPDATE trades SET net_pnl_pct=-1 WHERE id='t0'",
    "UPDATE trades SET signal_data=json_set(signal_data,'$.pending_close_reconcile',1) WHERE id='t0'",
    "UPDATE trades SET signal_data=json_set(signal_data,'$.validation_result_id','other') WHERE id='t0'",
    "DELETE FROM trades WHERE id='t0'",
    "UPDATE backtest_results SET metrics_json=json_object('total_trades',3) WHERE result_id='validated'",
])
def test_pending_trial_rechecks_the_original_paper_period(paper: None, correction: str) -> None:
    routes.start_strategy_probation("S1", _reviewed())
    _trade("S1", tid="later", opened_days_ago=0)
    assert probation.entry_permission("S1")[1] == 0.75
    with db.get_db_immediate() as conn:
        assert conn.execute(correction).rowcount == 1
        before = conn.total_changes
        assert probation.entry_permission("S1", conn=conn)[1] == 0
        assert conn.total_changes == before


@pytest.mark.parametrize("race", [
    "policy_during_lot", "wallet_before_commit", "policy_before_commit", "lot_before_commit", "clock",
])
def test_commit_rechecks_the_complete_review(
    paper: None, monkeypatch: pytest.MonkeyPatch, race: str,
) -> None:
    body = _reviewed()
    ran: list[bool] = []

    def tighten(sid: str) -> str:
        paper_policy.save_paper_policy({"regular_trades": 10})
        ran.append(True)
        return "0.001"

    if race == "policy_during_lot":
        monkeypatch.setattr(access, "lot", tighten)
        monkeypatch.setattr(policy, "holdout_gate_reason", _read_existing_only)
    else:
        previous = brain.transition_stage

        def changed(*args: Any, **kwargs: Any) -> dict:
            assert kwargs["probation_context"]["pool_quote"]["terms"] == body.terms
            ran.append(True)
            if race == "wallet_before_commit":
                setup_account(3000)
            elif race == "policy_before_commit":
                paper_policy.save_paper_policy({"regular_trades": 10})
            elif race == "lot_before_commit":
                monkeypatch.setattr(access, "lot", lambda _: "0.01")
            else:
                monkeypatch.setattr(paper_windows, "monitored_days", lambda *a: 2)
            return previous(*args, **kwargs)

        monkeypatch.setattr(brain, "transition_stage", changed)
    _refused(body)
    assert ran == [True]


@pytest.mark.parametrize("defect", [
    {"entry_fee_usd": "pending"}, {"funding_usd": "0"}, {"partial_close": True},
    {"pending_close_reconcile": True}, {"pending_open_reconcile": True}, {"close_incomplete": True},
    {"fill_persistence_failed": True}, {"emergency_ledger_adjustment": True},
    {"entry_fee_usd": 10**350}, {"netting": True},
])
def test_incomplete_costs_cannot_consume_protected_work(
    paper: None, monkeypatch: pytest.MonkeyPatch, defect: dict,
) -> None:
    body = _reviewed()
    monkeypatch.setattr(policy, "holdout_gate_reason", _read_existing_only)
    with db.get_db() as conn:
        conn.execute("UPDATE trades SET signal_data=json_patch(signal_data,?) WHERE id='t0'", (json.dumps(defect),))
    assert get_strategy_performance()[0]["measurement_status"] == "partial"
    report = probation.entry_check("S1")
    assert not report["eligible"] and report["unresolved_trades"] == 1
    assert report["paper_return_pct"] is None
    _refused(body)
    probation.set_automation({"auto_entry": True}, actor="api", confirm="PROBATION")
    assert not probation.entry_check("S1", submit_holdout_when_clear=True)["holdout_submitted"]


@pytest.mark.parametrize("correction", ["pnl_usd='pending'", "size=0", "entry_price=0"])
def test_unmeasured_kernel_close_cannot_support_admission(
    paper: None, monkeypatch: pytest.MonkeyPatch, correction: str,
) -> None:
    body = _reviewed()
    monkeypatch.setattr(policy, "holdout_gate_reason", _read_existing_only)
    with db.get_db() as conn:
        conn.execute(f"UPDATE trades SET {correction} WHERE id='t0'")
    assert get_strategy_performance()[0]["measurement_status"] == "partial"
    report = probation.entry_check("S1")
    assert not report["eligible"] and report["unresolved_trades"] == 1
    _refused(body)


@pytest.mark.parametrize("defect", ["stop", "equity", "lot", "coarse_lot"])
def test_readiness_requires_an_executable_tier(
    paper: None, monkeypatch: pytest.MonkeyPatch, defect: str,
) -> None:
    def unavailable(sid: str) -> str:
        raise access.LotUnavailable("Refresh market lots")

    if defect == "lot":
        monkeypatch.setattr(access, "lot", unavailable)
    elif defect == "coarse_lot":
        monkeypatch.setattr(access, "lot", lambda _: "1")
    else:
        monkeypatch.setattr(access, "lot", _deny)
        if defect == "equity":
            setup_account(20)
            assert routes.read_strategy_trial_fit("S1")["fit"] == "neither_fits"
        else:
            with db.get_db() as conn:
                conn.execute("UPDATE trades SET signal_data=json_remove(signal_data,'$.stop_loss_price')")
    monkeypatch.setattr(probation, "_notify", _deny)
    monkeypatch.setattr(policy, "holdout_gate_reason", _read_existing_only)
    report = probation.entry_check("S1")
    assert not report["eligible"] and any(c["key"] == "pool_fit" for c in report["failing"])
    assert not pipeline_explain.explain_strategy("S1")["strategy"]["promotable"]
    out: dict[str, list[str]] = {"started": [], "ready": []}
    probation.refresh_paper_candidates(out)
    assert out == {"started": [], "ready": []}


@pytest.mark.parametrize("change", ["wallet", "earlier_evidence", "lot"])
def test_ready_cache_and_pending_notification_recheck_eligibility(
    paper: None, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    notifications: list[str] = []
    monkeypatch.setattr(probation, "_notify", lambda sid, *_a, **_kw: notifications.append(sid))
    monkeypatch.setattr(policy, "holdout_gate_reason", _read_existing_only)
    out: dict[str, list[str]] = {"started": [], "ready": []}
    probation.refresh_paper_candidates(out)
    assert notifications == out["ready"] == ["S1"]
    ready = probation.current_ready_entries()
    assert ready[0]["eligible"]
    assert probation.ready_cache()["strategies"] == ready
    if change == "wallet":
        setup_account(20)
    elif change == "lot":
        monkeypatch.setattr(access, "lot", lambda _: "1")
    else:
        with db.get_db() as conn:
            conn.execute("""UPDATE trades SET signal_data=json_set(signal_data,'$.entry_fee_usd','pending')
                WHERE id='t0'""")
    assert not probation.current_ready_entries()[0]["eligible"]
    assert not probation.ready_cache()["strategies"][0]["eligible"]
    # A previously valid report may also become stale while the watchdog
    # finishes scanning other strategies. Reproduce that interleaving.
    db.kv_set(probation.READY_KV_KEY, {})
    monkeypatch.setattr(probation, "_ready_entries", lambda *_a, **_kw: ready)
    probation.refresh_paper_candidates(out)
    assert notifications == out["ready"] == ["S1"]


def test_normal_exception_requires_current_terms_and_a_second_review(paper: None) -> None:
    setup_account(250)
    quote = routes.read_strategy_trial_fit("S1")
    assert quote["fit"] == "normal_only"
    assert not probation.entry_check("S1")["eligible"]
    request = routes.NormalSizeExceptionBody(
        terms="old", strategy_version=quote["strategy_version"], account_scope=quote["account_scope"],
        max_loss_usd=quote["normal_stress_risk_usd"], confirm="NORMAL SIZE",
    )
    with pytest.raises(HTTPException):
        routes.grant_strategy_normal_size_exception("S1", request)
    request.terms = quote["terms"]
    with db.get_db() as conn:
        conn.execute("UPDATE trades SET net_pnl_pct=0.02 WHERE id='t0'")
    with pytest.raises(HTTPException):
        routes.grant_strategy_normal_size_exception("S1", request)
    assert not db.kv_get(access.EXCEPTIONS)
    request.terms = routes.read_strategy_trial_fit("S1")["terms"]
    response = routes.grant_strategy_normal_size_exception("S1", request)
    body = _reviewed()
    assert body.terms != request.terms
    started = routes.start_strategy_probation("S1", body)
    assert started["first_live_trial"]["normal_exception_id"] == response["exception"]["exception_id"]
    assert probation.entry_permission("S1")[1] == 1
    routes.revoke_strategy_normal_size_exception("S1")
    assert probation.entry_permission("S1")[1] == 0


def test_automatic_admission_still_requires_current_opt_in(paper: None) -> None:
    with pytest.raises(probation.ProbationError, match="disabled"):
        probation.start("S1", actor=probation.ACTOR)
    probation.set_automation({"auto_entry": True}, actor="api", confirm="PROBATION")
    started = probation.start("S1", actor=probation.ACTOR)
    assert started["first_live_trial"]["tier_pct"] == 75


@pytest.fixture
def trial(forven_db: object, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> list[dict]:
    """A past first-live cycle with separate strict IOC and verified fee/funding receipts."""
    setup_account(1000)
    db.kv_set(live_netting.SETTINGS_KV_KEY, {"live_netting_enabled": True})
    live_netting._invalidate_enabled()
    live_netting._ensure_schema()
    paper_policy.save_paper_policy({"first_live_cycles": getattr(request, "param", 1)})
    monkeypatch.setattr(costs, "_account", lambda: (False, "a"))
    monkeypatch.setattr(live_netting, "_stop_account", lambda *_: "a")
    binding = {"result_id": "validated", "engine_version": 14, "timeframe": "1h", "trade_mode": "both"}
    monkeypatch.setattr("forven.strategies.execution_contract.execution_binding", lambda *a, **kw: (binding, None))
    monkeypatch.setattr(probation, "backtest_returns", lambda *a, **kw: ([0.01, -0.02, 0.03] * 40, {}))
    _strategy(days_in_stage=14)
    _trade("S1", tid="prior", opened_days_ago=11)
    at = (_REVIEW - timedelta(days=5)).isoformat()
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE strategies SET symbol='ETH/USDT', timeframe='1h' WHERE id='S1'")
        conn.execute("""UPDATE trades SET asset='ETH', timeframe='1h', net_pnl_pct=0.01,
            signal_data=json_set(signal_data,'$.funding_complete',json('true'),'$.stop_loss_price',95,
            '$.entry_finalization_state','finalized_direct','$.kernel_requested_size_fraction',0.2)""")
        quote = access.offer(conn, "S1", "0.001")
        assert quote["recommended_tier_pct"] == 50
        conn.execute("UPDATE strategies SET stage='live_graduated', status='live_graduated', stage_changed_at=?", (at,))
        probation.record_admission(conn, "S1", actor="api", entered_at=at, size=50, bypassed=[], probation=True)
        conn.execute("""INSERT INTO strategy_events(strategy_id,from_state,to_state,actor,created_at)
            VALUES('S1','paper','live_graduated','api',?)""", (at,))
        access.register(conn, "S1", quote, at, "api", "prior-review")
    assert probation.entry_permission("S1")[1] == 0.5
    opened = (_REVIEW + timedelta(hours=3)).replace(minute=5, second=4, microsecond=0)
    fills, funding = _add_netted_trade(
        "S1", "validated", hour_id=1, start=opened, end=opened + timedelta(minutes=70), entry_oid=10, exit_oid=12,
    )
    for fill in fills:
        fill.update(sz="0.2", fee="0.008")
    funding[0]["delta"].update(szi="0.2", usdc="-0.04")
    monkeypatch.setattr(costs, "_read_account", lambda *a: (fills, funding))
    db.kv_set("forven:live_netting:last_sweep", {
        "network": "mainnet", "account": "a", "at": time.time(), "positions": {}, "resting_stops": {},
        "mismatched": False, "confirmed": False, "disaster_fired": False,
    })
    sent = int(opened.timestamp() * 1000)
    with db.get_db_immediate() as conn:
        conn.execute("""UPDATE trades SET status='OPEN', size=0.2, leverage=1, pnl_usd=0.2, pnl_pct=0.01, fees_pct=0.0006,
            net_pnl_pct=0.0094, signal_data=json_set(signal_data,'$.portfolio_decision_id','D',
            '$.entry_exchange_client_order_id','client','$.sizing_loss_at_stop_usd',1,'$.close_reason','signal',
            '$.stop_loss_price',95) WHERE id='1'""")
        conn.execute("""INSERT INTO portfolio_strict_preflights
            VALUES('1','attempt','terms',1,1,?,?,'0.2','100','100','95','1')""", (sent - 200, sent - 100))
        conn.execute("INSERT INTO portfolio_strict_intents VALUES('event','1',NULL)")
        conn.execute("""INSERT INTO portfolio_strict_context
            VALUES('1',?,'acct','scanner','S1','ETH','long','main',1,'D',?)""", (scope_id("verified"), sent))
        conn.execute("""INSERT INTO portfolio_strict_submissions
            VALUES('1','acct','client','D',?,'ETH','long','0.2','100','95','1')""", (sent,))
        assert acknowledge(
            conn, trade_id="1", attempt="attempt", client_id="client", venue_id="10", stop_id=None,
            target_id=None, received_ms=sent + 300,
            evidence={"fill_price": "100", "filled_units": "0.2", "submitted_ms": sent},
        )
        _save_first(conn, "1", "disaster_stop", sent + 1200)
        assert conn.execute("SELECT count(*) FROM portfolio_first_protection WHERE trade_id='1'").fetchone()[0] == 1
        conn.execute("UPDATE trades SET status='CLOSED' WHERE id='1'")
    assert costs.review_all_pending()["verified_trades"] == 1
    assert probation.entry_permission("S1")[1] == 0
    return fills


def test_valid_costs_for_a_replacement_order_cannot_settle_the_acknowledged_order(trial: list[dict]) -> None:
    with db.get_db_immediate() as conn:
        conn.execute("""UPDATE trades SET signal_data=json_set(signal_data,'$.entry_exchange_order_id','999')
            WHERE id='1'""")
    trial[0].update(oid=999, tid=1199)
    assert costs.review_all_pending()["verified_trades"] == 1
    assert not access.settle("S1", operator="api")
    assert probation.entry_permission("S1")[1] == 0


def test_missing_cycle_start_cannot_hide_a_prior_close(trial: list[dict]) -> None:
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE trades SET opened_at=NULL WHERE id='1'")
    assert probation.entry_permission("S1")[1] == 0
    assert not access.settle("S1", operator="api")


def test_scanner_receipt_survives_a_rate_limit_and_a_shared_coin_leverage(
    venue: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Use the order writer and recording SDK, then supply a synthetic independent close."""
    tid = seed(venue, monkeypatch)
    with db.get_db() as conn:
        conn.execute("""UPDATE trades SET signal_data=json_set(signal_data,'$.portfolio_decision_id','D',
            '$.validation_result_id','R','$.kernel_managed',json('true')) WHERE id=?""", (tid,))
    db.kv_set(live_netting.SETTINGS_KV_KEY, {"live_netting_enabled": True})
    live_netting._invalidate_enabled()
    live_netting._ensure_schema()
    monkeypatch.setattr(live_netting, "exchange_positions", lambda *a, **kw: {})
    monkeypatch.setattr(live_netting, "_stop_account", lambda *_: "a")
    monkeypatch.setattr(live_netting, "after_fill", lambda *a, **kw: None)
    monkeypatch.setattr(live_netting, "coin_leverage", lambda *a: 3)

    class Limited(RuntimeError):
        status_code = 429

    response = venue.bulk_orders.return_value
    response["response"]["data"]["statuses"] = [{"filled": {"oid": 11, "avgPx": "100", "totalSz": "1"}}]
    venue.bulk_orders.side_effect = [Limited(), response]
    monkeypatch.setattr(hyperliquid, "_HL_RATELIMIT_BASE_BACKOFF_SECONDS", 0)
    start = time.time_ns() // 1_000_000
    result = scanner._execute_direct("open", tid, "S1", "BTC", "long", 1, 100, stop_loss=95)
    assert result["filled_size"] == 1 and venue.bulk_orders.call_count == 2
    with db.get_db_immediate() as conn:
        trade = dict(conn.execute("SELECT * FROM trades WHERE id=?", (tid,)).fetchone())
        _save_first(conn, tid, "disaster_stop", time.time_ns() // 1_000_000)
        sd = json.loads(trade["signal_data"])
        assert sd["exchange_leverage"] == 3 and sd["portfolio_execution"]["attempts"] == 2
        sd.update(close_reason="signal", sizing_loss_at_stop_usd=5, netting_close_mode="reduce")
        trade.update(signal_data=json.dumps(sd), closed_at=time.time(), fill_exit_price=101, cost_source="independent",
                     verified_costs={"fees_usd": 0.15, "funding_usd": 0.05, "net_usd": 0.8},
                     actual_cost_usd=0.2, modeled_cost_usd=0.3)
        contract = {"result_id": "R", "timeframe": "4h"}
        assert access.proof(conn, trade, contract, start)
        reserved = conn.execute("SELECT reserved_usd FROM portfolio_strict_preflights WHERE trade_id=?", (tid,)).fetchone()
        recovered = dict(sd, entry_finalization_state="finalized_reconciled", sizing_loss_at_stop_usd=float(reserved[0]))
        assert access.proof(conn, dict(trade, signal_data=json.dumps(recovered)), contract, start)
        with pytest.raises(ValueError):
            access.proof(conn, trade, dict(contract, trade_mode="short_only"), start)
        sd["portfolio_execution"]["limit"] = "1"
        with pytest.raises(ValueError):
            access.proof(conn, dict(trade, signal_data=json.dumps(sd)), contract, start)
        conn.execute("UPDATE portfolio_strict_intents SET event_key='other'")
        with pytest.raises(ValueError):
            access.proof(conn, trade, contract, start)


@pytest.mark.parametrize("correction", [
    "UPDATE portfolio_strict_preflights SET leverage=10",
    "UPDATE portfolio_strict_preflights SET confirmed_ms=confirmed_ms+86400000",
    "UPDATE portfolio_strict_preflights SET upper_price='1',worst_price='1'",
    "UPDATE portfolio_strict_acknowledgements SET evidence=json_set(evidence,'$.submitted_units','0.1')",
    "UPDATE portfolio_strict_acknowledgements SET evidence=json_set(evidence,'$.limit','1')",
    "UPDATE portfolio_strict_acknowledgements SET evidence=json_set(evidence,'$.submitted_ms',1)",
    "UPDATE portfolio_strict_acknowledgements SET evidence=json_remove(evidence,'$.submitted_ms')",
    "UPDATE portfolio_strict_context SET source='manual'",
    "UPDATE portfolio_strict_submissions SET submitted_ms=submitted_ms+100",
])
def test_inconsistent_order_cannot_earn_trial_credit(trial: list[dict], correction: str) -> None:
    with db.get_db_immediate() as conn:
        assert conn.execute(correction).rowcount == 1
    assert not access.settle("S1", operator="api")
    assert probation.entry_permission("S1")[1] == 0
    assert db.kv_get(access.TRIALS)["S1"]["completed_cycles"] == 0


def test_inflated_initial_risk_cannot_pass_even_with_fresh_costs(trial: list[dict]) -> None:
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE trades SET signal_data=json_set(signal_data,'$.sizing_loss_at_stop_usd',200) WHERE id='1'")
    assert costs.review_all_pending()["verified_trades"] == 1
    assert not access.settle("S1", operator="api")
    assert probation.entry_permission("S1")[1] == 0


@pytest.mark.parametrize("settled", [False, True])
def test_paper_correction_blocks_only_an_unfinished_trial(trial: list[dict], settled: bool) -> None:
    if settled:
        assert access.settle("S1", operator="api")
    stored = db.kv_get(access.TRIALS)
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE trades SET net_pnl_pct=-1 WHERE id='prior'")
    assert not access.settle("S1", operator="api")
    assert probation.entry_permission("S1")[1] == (1 if settled else 0)
    assert db.kv_get(access.TRIALS) == stored


@pytest.mark.parametrize("trial", [1, 2], indirect=True)
@pytest.mark.parametrize("correction", [
    "UPDATE trades SET fill_exit_price=81 WHERE id='1'",
    "UPDATE portfolio_strict_acknowledgements SET venue_id='999'",
    "UPDATE portfolio_strict_acknowledgements SET evidence=json_set(evidence,'$.filled_units','0.1')",
    "UPDATE portfolio_strict_acknowledgements SET evidence=json_set(evidence,'$.attempts',2)",
    "UPDATE portfolio_strict_submissions SET client_id='other'",
    "UPDATE portfolio_strict_preflights SET units='0.1'",
    "UPDATE portfolio_strict_preflights SET terms='revised'",
    "UPDATE portfolio_strict_preflights SET confirmed_ms=confirmed_ms+1",
    "UPDATE portfolio_strict_context SET scope_id='different'",
    "UPDATE portfolio_strict_intents SET refused_ms=123",
    "DELETE FROM portfolio_first_protection",
])
def test_corrected_cycle_blocks_next_entry_but_preserves_prior_receipts(
    trial: list[dict], correction: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert trial
    monkeypatch.setattr(costs, "_read_account", _deny)
    full = paper_policy.get_paper_policy()["first_live_cycles"] == 1
    assert access.settle("S1", operator="api") is full
    assert probation.entry_permission("S1")[1] == (1 if full else 0.5)
    stored = db.kv_get(access.TRIALS)
    with db.get_db_immediate() as conn:
        conn.execute(correction)
        before = conn.total_changes
        reason, fraction, _ = probation.entry_permission("S1", conn=conn)
        assert reason and fraction == 0 and conn.total_changes == before
    assert not access.settle("S1", operator="api")
    assert db.kv_get(access.TRIALS) == stored
