"""Keep position management pinned across upgrades, with all dispatchers disconnected."""

from __future__ import annotations

import json
from datetime import timedelta
from unittest.mock import Mock

import pytest

from forven import scanner
from forven.db import get_db
from forven.engine_provenance import BACKTEST_ENGINE_VERSION
from forven.strategies import backtest, execution_contract, paper_reconcile, registry
from forven.strategies.execution_kernel import KernelResult
from tests.test_paper_revalidation import _seed
from tests.test_promotion_execution_contract import _contract
from tests.test_scanner_kernel_paper_integration import _frame


@pytest.fixture(autouse=True)
def _runtime(forven_db: object) -> None:
    registry.discover(include_custom=False)


def _admission(stage: str = "paper", **changes: object) -> dict:
    """Give the live book a separate, operator-accepted baseline after paper."""
    controls = {"sizing_mode": "fraction", "risk_per_trade": 0.01, "stop_loss_pct": 2.5}
    contract = _contract(leverage=3.0, warmup=245, initial_capital=7321.0, trade_mode="both",
                         regime_gate=True, execution_controls=controls)
    contract.update(engine_version=BACKTEST_ENGINE_VERSION - 1)
    contract.update(changes)
    accepted = {"contract": contract, "verified": True, "result_id": "previous"}
    with get_db() as conn:
        _seed(conn, "example", stage=stage, original=False)
        if stage == "paper":
            conn.execute("UPDATE strategy_events SET details_json=? WHERE strategy_id='example'",
                         (json.dumps({"execution_validation": accepted}),))
        else:
            admission = conn.execute(
                """INSERT INTO strategy_events (strategy_id,from_state,to_state,actor)
                   VALUES ('example','paper','live_graduated','user')""",
            ).lastrowid
            proof = {
                "event": "live_execution_baseline", "research_gates_revalidated": False,
                "live_admission_event_id": admission,
                "execution_validation": {**accepted, "scope": "existing_live_execution"},
            }
            conn.execute(
                """INSERT INTO strategy_events (strategy_id,from_state,to_state,actor,reason,details_json)
                   VALUES ('example','live_graduated','live_graduated','user','reviewed settings',?)""",
                (json.dumps(proof),),
            )
    return contract


@pytest.mark.parametrize("stage,lane,leg", [
    ("paper", "paper", "ETH"), ("live_graduated", "live", "ETH"), ("paper", "paper", "BTC"),
])
def test_only_recorded_closes_and_refreshes_survive_an_engine_hold(
    monkeypatch: pytest.MonkeyPatch, stage: str, lane: str, leg: str,
) -> None:
    expected = _admission(stage)
    strategy = scanner._load_deployed_strategies()["example"]
    assert not strategy["execution_contract"]
    assert "engine changed" in strategy["execution_identity_error"]
    assert strategy["exit_only_settings"] == expected
    assert "engine changed" in execution_contract.current_execution_error("example", "previous")

    if leg != "ETH":
        parent = strategy
        strategy = scanner._container_leg(parent, leg, ["ETH", "BTC"])
        assert strategy["exit_only_settings"]["asset"] == strategy["exit_only_settings"]["params"]["_asset"] == leg
        assert parent["exit_only_settings"] == expected
        strategy["paper_exits_only"] = True
    frame = _frame()
    now = frame.index[-1].to_pydatetime() + timedelta(hours=1)
    old, recent, fresh = map(str, frame.index[-3:])
    positions = [
        {"status": "open", "direction": side, "entry_time": when, "_row": {"asset": leg, "execution_type": lane}}
        for side, when in [("long", old), ("short", recent)]
    ]
    simulation = Mock(return_value=KernelResult(
        closed_trades=[{"direction": "long", "entry_time": old}, {"direction": "short", "entry_time": fresh}],
        open_positions={"short": {"entry_time": recent}, "long": {"entry_time": fresh}},
    ))
    monkeypatch.setattr(backtest, "run_strategy_execution", simulation)
    monkeypatch.setattr(scanner, "fetch_candles", lambda *_a, **_kw: frame)
    monkeypatch.setattr(scanner, "_shared_enriched_scan_frame", lambda df, *_: df)
    monkeypatch.setattr(scanner, "_enrich_scan_frame", lambda df, *_: df)
    monkeypatch.setattr(scanner, "_kernel_walk_cache_key", lambda *_a, **_kw: None)
    monkeypatch.setattr(scanner, "get_now", lambda: now)
    monkeypatch.setattr(scanner, "_resolve_paper_go_live", lambda *_: frame.index[0])
    monkeypatch.setattr(scanner, "_paper_test_local_execution_for", lambda *_: False)
    monkeypatch.setattr(scanner, "_live_sizing_slice", lambda: (None, None))
    monkeypatch.setattr(scanner, "_paper_sizing_equity", lambda *_: 100.0)
    monkeypatch.setattr(scanner, "_kernel_recorded_trades", lambda *_: positions)
    monkeypatch.setattr(scanner, "_kernel_handle_manual_exits", lambda *_a, **_kw: [])
    monkeypatch.setattr(scanner, "_kernel_handle_late_entry_exits", lambda *_a, **_kw: [])
    attempted = []
    reconcile = paper_reconcile.reconcile

    def inspect(*args: object, **kwargs: object) -> list[paper_reconcile.ReconcileAction]:
        planned = reconcile(*args, **kwargs)
        attempted.extend(action.kind for action in planned)
        return planned

    monkeypatch.setattr(paper_reconcile, "reconcile", inspect)
    for kind in ("open", "close", "refresh"):
        for destination in ("paper", "live"):
            monkeypatch.setattr(scanner, f"_kernel_{kind}_{destination}_trade", Mock(side_effect=pytest.fail))
    close, refresh = Mock(return_value="closed"), Mock(return_value="refreshed")
    monkeypatch.setattr(scanner, f"_kernel_close_{lane}_trade", close)
    monkeypatch.setattr(scanner, f"_kernel_refresh_{lane}_trade", refresh)
    actions = scanner.manage_positions_via_kernel("example", strategy, execution_type=lane)
    assert set(attempted) == {"open", "backfill", "refresh", "close"}
    assert actions == ["closed", "refreshed"]
    assert close.call_count == refresh.call_count == 1
    assert close.call_args.args[2].recorded == positions[0]
    assert refresh.call_args.args[-1].recorded == positions[1]
    for key in ("leverage", "warmup", "initial_capital", "fee_bps", "slippage_bps", "include_funding",
                "execution_controls", "trade_mode", "regime_gate"):
        assert simulation.call_args.kwargs[key] == expected[key]
    assert not strategy["execution_contract"]
    assert "engine changed" in execution_contract.current_execution_error("example", "previous")


@pytest.mark.parametrize("changes", [
    {"engine_version": None}, {"engine_version": True}, {"engine_version": 0},
    {"engine_version": BACKTEST_ENGINE_VERSION + 1}, {"version": 0}, {"execution_model": "legacy"},
    {"asset": "BTC"}, {"params": {"_asset": "BTC"}}, {"timeframe": "4h"},
    {"params_hash": "changed"}, {"runtime_type": "other"},
    {"execution_identity": {}}, {"trade_mode": "bad"}, {"fee_bps": -1}, {"warmup": 0},
    {"execution_controls": {"sizing_mode": "atr", "atr_stop_multiplier": -3}},
    {"execution_controls": {"sizing_mode": "atr", "atr_stop_multiplier": True}},
])
def test_unsupported_or_damaged_settings_are_not_recovered(changes: dict) -> None:
    _admission(**changes)
    strategy = scanner._load_deployed_strategies()["example"]
    assert strategy["execution_identity_error"]
    assert not strategy["execution_contract"] and not strategy["exit_only_settings"]


@pytest.mark.parametrize("mutation", [
    "UPDATE strategies SET params='{\"rsi_period\":99}'",
    "UPDATE strategies SET metrics='{\"execution_identity\":{\"source_sha256\":\"old\"}}'",
    "UPDATE strategy_events SET details_json=json_set(details_json,'$.execution_validation.verified',0)",
    "UPDATE strategy_events SET details_json=json_remove(details_json,'$.execution_validation.result_id')",
    "UPDATE strategy_events SET details_json=json_remove(details_json,'$.execution_validation.contract.fee_bps')",
    "UPDATE strategy_events SET details_json=json_remove(details_json,'$.execution_validation.contract.execution_controls')",
])
def test_stale_contract_cannot_hide_another_identity_or_approval_error(mutation: str) -> None:
    _admission()
    with get_db() as conn:
        conn.execute(mutation)
    strategy = scanner._load_deployed_strategies()["example"]
    assert not strategy["execution_contract"] and not strategy["exit_only_settings"]
    assert strategy["execution_identity_error"]


def test_current_contract_keeps_ordinary_authority() -> None:
    _admission(engine_version=BACKTEST_ENGINE_VERSION)
    strategy = scanner._load_deployed_strategies()["example"]
    assert strategy["execution_contract"]["result_id"] == "previous"
    assert not strategy["exit_only_settings"] and not strategy["execution_identity_error"]
    assert execution_contract.current_execution_error("example", "previous") is None


def test_a_damaged_live_replacement_never_falls_back_to_the_paper_settings() -> None:
    _admission("live_graduated")
    with get_db() as conn:
        conn.execute(
            """UPDATE strategy_events SET details_json=json_remove(details_json,'$.execution_validation.result_id')
               WHERE from_state='live_graduated'""",
        )
    strategy = scanner._load_deployed_strategies()["example"]
    assert not strategy["execution_contract"] and not strategy["exit_only_settings"]
    assert "unverified" in strategy["execution_identity_error"]
