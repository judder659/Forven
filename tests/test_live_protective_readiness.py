"""Live protection is an execution requirement, independent of research merit."""

import json

import pytest

from forven import policy, probation, scanner
from forven.db import get_db
from forven.engine_provenance import BACKTEST_ENGINE_VERSION
from forven.probation_feedback import classify_probation_check
from forven.strategies.paper_reconcile import ReconcileAction
from forven.strategies.sizing import has_live_protective_stop
from tests.live_authorization import authorize_full_size
from tests.test_engine_upgrade_exits import _admission
from tests.test_probation import _strategy, _trade
from tests.test_probation import admission_env as admission_env
from tests.test_promotion_execution_contract import _contract as execution_contract


def _contract(profile: dict) -> dict:
    return {
        "result_id": "validated", "timeframe": "4h", "trade_mode": "both",
        "execution_controls": None, "params": {"execution_profile": profile},
    }


@pytest.mark.parametrize("profile", [
    {}, {"sizing_mode": "atr"}, {"stop_loss_pct": 2.0},
    {"time_stop_bars": 40, "trailing_stop_pct": 1.5},
])
def test_default_atr_fixed_and_trailing_profiles_are_supported(profile: dict) -> None:
    assert has_live_protective_stop(_contract(profile))


@pytest.mark.parametrize("profile", [
    {"time_stop_bars": 40}, {"take_profit_pct": 2}, {"sizing_mode": "fixed", "fixed_size": 0.4},
    {"time_stop_bars": 40, "trailing_stop_pct": "nan", "stop_loss_pct": 0},
])
def test_only_honoured_controls_supply_protection(profile: dict) -> None:
    contract = _contract(profile)
    contract["params"]["stop_loss_pct"] = 3
    assert not has_live_protective_stop(contract)
    contract["execution_controls"] = {"stop_loss_pct": 1}
    assert has_live_protective_stop(contract)
    contract["params"]["execution_profile"] = {"sizing_mode": "atr"}
    contract["execution_controls"] = profile
    assert not has_live_protective_stop(contract)


@pytest.mark.usefixtures("admission_env")
@pytest.mark.parametrize("submit", ["submit_holdout", "submit_holdout_when_clear"])
def test_missing_protection_holds_probation_before_holdout(monkeypatch: pytest.MonkeyPatch, submit: str) -> None:
    _strategy()
    for _ in range(5):
        _trade("S1")
    contract = _contract({"time_stop_bars": 40})
    monkeypatch.setattr(probation, "_binding", lambda row: (contract, None))
    monkeypatch.setattr("forven.paper_door.holdout_at_paper", lambda cfg: False)
    monkeypatch.setattr(probation, "_holdout_missing", lambda sid: True)
    requests = []
    monkeypatch.setattr(policy, "holdout_gate_reason", lambda sid, submit, stage: requests.append(submit))

    report = probation.entry_check("S1", **{submit: True})
    assert not report["eligible"] and not report["holdout_submitted"]
    assert requests == [False]
    hold, = report["failing"]
    assert hold["code"] == "protective_stop_missing"
    assert hold["ok"] is None and not hold["bypassable"]
    kind, code, (action, _) = classify_probation_check(hold)
    assert (kind, code, action) == ("evidence", "protective_stop_missing", "review_strategy")
    row = probation._strategy_row("S1")
    assert row["stage"] == "paper" and probation.admission_version(row) is None

    contract["params"]["execution_profile"]["stop_loss_pct"] = 2
    assert probation.entry_check("S1", **{submit: True})["eligible"]
    assert requests == [False, True]
    assert probation.admission_version(row) is not None


@pytest.mark.usefixtures("forven_db", "liquid_market")
def test_missing_price_blocks_before_live_reservation(monkeypatch: pytest.MonkeyPatch) -> None:
    authorize_full_size("S1")
    monkeypatch.setattr("forven.exchange.risk.can_open", lambda *a, **kw: (True, 0.01, "ok"))
    monkeypatch.setattr(scanner, "_get_real_account_equity", lambda: 10000.0)
    notices = []
    monkeypatch.setattr(scanner, "_notify_live_open_blocked", lambda *args: notices.append(args))
    for name in ("_open_trade_db", "register", "_execute_direct"):
        monkeypatch.setattr(scanner, name, lambda *a, **kw: pytest.fail("unprotected order reached reservation"))
    action = ReconcileAction("open", "long", "t", position={
        "entry_price": 100.0, "size_fraction": 0.5, "stop_price": None, "trail_pct": None,
    })
    contract = _contract({"time_stop_bars": 40})
    msg = scanner._kernel_open_live_trade(
        "S1", {"asset": "BTC", "params": contract["params"], "execution_contract": contract},
        action, sizing_equity=10000.0, leverage=1.0,
    )
    assert "BLOCKED" in msg and "protective stop" in msg
    assert notices[0][-1] == "protective_stop_missing"


@pytest.mark.usefixtures("forven_db")
def test_legacy_live_gate_holds_existing_verified_profile_without_a_strike(monkeypatch: pytest.MonkeyPatch) -> None:
    _strategy()
    record = policy.PaperForwardRecord([0.01] * 5, [0.01] * 5, contract=_contract({"time_stop_bars": 40}))
    monkeypatch.setattr(policy, "paper_forward_record", lambda *args: record)
    monkeypatch.setattr(policy, "holdout_gate_reason", lambda *a, **kw: pytest.fail("premature holdout"))
    cfg = {"paper_trading": {"live_strict_robustness_enabled": False, "live_gate_mode": "fixed",
                             "min_paper_days": 3, "min_closed_trades": 3}}
    passed, reason = policy._evaluate_paper_gate("S1", cfg)
    assert not passed
    for detail in (reason, str(reason), f"Gate failure: {reason}"):
        assert policy.classify_rejection_reason(detail) == ("protective_stop_missing", "evidence")


@pytest.mark.usefixtures("forven_db")
@pytest.mark.parametrize("stage", ["paper", "live_graduated"])
def test_hold_is_visible_only_in_live_and_keeps_exit_settings(stage: str) -> None:
    from forven.strategies.execution_check import execution_check

    params = {"execution_profile": {"time_stop_bars": 40}}
    contract = _admission(stage, **{**execution_contract(params=params), "engine_version": BACKTEST_ENGINE_VERSION})
    with get_db() as conn:
        conn.execute("UPDATE strategies SET params=? WHERE id='example'", (json.dumps(params),))
    strategy = scanner._load_deployed_strategies()["example"]
    assert strategy["execution_contract"] == {**contract, "result_id": "previous"}
    diagnostic = scanner._LAST_STRATEGY_LOAD_DIAGNOSTICS["example"]
    review = execution_check("example")
    assert review["accepted"]["verified"] is True
    assert review["executable"] is (stage == "paper")
    if stage == "paper":
        assert not strategy["execution_identity_error"]
        assert diagnostic["execution_decision"] == "loaded"
    else:
        assert review["kind"] == "protective_stop_missing"
        assert review["reason"] == strategy["execution_identity_error"]
        assert not any(review["actions"].values()) and not review["candidates"]
        assert "protective stop" in strategy["execution_identity_error"]
        assert diagnostic["execution_decision"] == "manage_existing_only"
        assert diagnostic["blocked_reason"] == strategy["execution_identity_error"]
        item = {"strategy_id": "example", "strategy": strategy}
        assert scanner._confirmed_flat_entry_hold(item, {}) == diagnostic["blocked_reason"]
        assert scanner._confirmed_flat_entry_hold(item, {"existing": {"status": "OPEN"}}) is None
