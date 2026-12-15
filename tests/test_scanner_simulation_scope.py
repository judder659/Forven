"""One simulation flag, one local execution scope, no test orders on real positions."""
from pathlib import Path
from unittest.mock import Mock

import pytest

from forven import db, scanner


@pytest.mark.parametrize("stage", ["live_graduated", "deployed", "paper", "paper_trading"])
def test_stale_local_toggle_cannot_route_test_entries_to_an_exchange(forven_db: Path, stage: str) -> None:
    db.kv_set("forven:settings", {
        "paper_test_mode_enabled": True,
        "paper_test_local_execution_only": False,
        "paper_stage_local_execution_only": False,
    })
    assert scanner._paper_test_local_execution_for({"stage": stage})


@pytest.mark.parametrize("outcome", [True, False, RuntimeError("competing writer")])
def test_expiry_does_not_change_the_scope_of_the_scan_that_observed_it(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, outcome: bool | Exception,
) -> None:
    from forven.api_domains import paper

    deadline = "2000-01-01T12:00:00+00:00"
    db.kv_set("forven:settings", {"paper_test_mode_enabled": True})
    db.kv_set("paper_service_state", {"high_activity_test": True, "high_activity_test_expires_at": deadline})
    expire = Mock(side_effect=outcome if isinstance(outcome, Exception) else None, return_value=outcome)
    monkeypatch.setattr(paper, "_expire_paper_test_settings", expire, raising=False)
    write = Mock()
    monkeypatch.setattr(scanner, "kv_set", write)
    assert scanner._paper_test_mode_enabled()
    expire.assert_called_once_with(deadline)
    write.assert_not_called()


def _trade(lane: str) -> dict:
    return {
        "id": f"t-{lane}", "asset": "ETH", "entry_price": 100, "size": 1, "direction": "long",
        "execution_type": lane,
        "signal_data": {"entry_exchange_order_id": "1212", "exchange_stop_order_id": "1213"} if lane == "live" else {},
    }


@pytest.mark.parametrize("mode,forced", [("paper", True), ("paper", False), ("live", True), ("live", False)])
def test_simulation_never_books_a_real_close_or_cancels_real_protection_for_a_local_fill(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, mode: str, forced: bool,
) -> None:
    db.kv_set("forven:settings", {"paper_test_mode_enabled": True, "paper_test_local_execution_only": True})
    monkeypatch.setattr("forven.config.get_execution_mode", lambda: mode)
    monkeypatch.setattr(scanner, "_get_open_trades", lambda _: [_trade("live"), _trade("paper_challenger")])
    direct = Mock(return_value={"_close_reconcile_state": "confirmed"})
    local, closed, cleared = Mock(), Mock(), Mock(return_value=[])
    monkeypatch.setattr(scanner, "_execute_direct", direct)
    monkeypatch.setattr(scanner, "_update_trade_fill", local)
    monkeypatch.setattr(scanner, "_close_trade_db", closed)
    monkeypatch.setattr(scanner, "_retire_trade_protection_orders", cleared)
    monkeypatch.setattr(scanner, "release", Mock())
    monkeypatch.setattr(scanner, "log_activity", Mock())
    scanner.manage_positions(
        "S00001", {"asset": "ETH", "stage": "live_graduated", "params": {"take_profit_pct": 1.5}},
        {"price": 102, "entry_signal": False, "exit_signal": True, "forced_test_signal": forced},
        account_equity=1_000,
    )
    assert [call.kwargs["trade_id"] for call in local.call_args_list] == ["t-paper_challenger"]
    expected = ["t-paper_challenger"]
    if mode == "live" and not forced:
        direct.assert_called_once()
        assert direct.call_args.kwargs["trade_id"] == "t-live" and direct.call_args.kwargs["action"] == "close"
        cleared.assert_called_once()
        expected.insert(0, "t-live")
    else:
        direct.assert_not_called()
        cleared.assert_not_called()
    assert [call.args[0] for call in closed.call_args_list] == expected


def test_visual_test_never_substitutes_synthetic_exits_for_real_signals(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(scanner, "_get_open_trades", lambda _: [_trade("live")])
    real_signal = {"price": 100, "entry_signal": False, "exit_signal": False}
    [row] = scanner._force_high_activity_signals([{
        "strategy_id": "S1", "strategy": {"stage": "live_graduated"}, "signal": real_signal,
    }])
    assert row["signal"] == real_signal
    assert scanner._paper_test_local_execution_for(row["strategy"])  # timer may already have expired


def test_forced_signal_remains_simulated_after_live_mode_resumes(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    db.kv_set("forven:settings", {"paper_test_mode_enabled": False})
    monkeypatch.setattr("forven.config.get_execution_mode", lambda: "live")
    monkeypatch.setattr(scanner, "_get_open_trades", lambda _: [])
    sizing = Mock(return_value=(None, {"reason": "no real sizing allowed"}))
    monkeypatch.setattr(scanner, "_live_sizing_slice", sizing)
    direct = Mock(side_effect=AssertionError("visual test reached a venue"))
    monkeypatch.setattr(scanner, "_execute_direct", direct)
    allowed = Mock(return_value=(False, 0, "intentionally refused"))
    monkeypatch.setattr(scanner, "can_open", allowed)
    scanner.manage_positions(
        "S00001", {"asset": "ETH", "stage": "live_graduated", "params": {}},
        {"price": 102, "entry_signal": True, "forced_test_signal": True}, account_equity=1_000,
    )
    sizing.assert_not_called()
    direct.assert_not_called()
    assert allowed.call_args.kwargs["execution_type"] == "paper_challenger"


@pytest.mark.parametrize("value", [True, "true", 1, "invalid", None, OSError("settings inaccessible"), "late"])
def test_submission_rechecks_test_mode_without_cached_settings(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, value: object,
) -> None:
    """Another process can enable paper tests after the scanner planned a live order."""
    monkeypatch.setattr(scanner, "_scanner_settings", lambda: {"paper_test_mode_enabled": False})
    monkeypatch.setattr(scanner, "_resolve_hyperliquid_testnet", lambda: True)
    monkeypatch.setattr(scanner, "_resolve_trade_vault_address", lambda *args, **kwargs: None)
    monkeypatch.setattr("forven.live_netting.active_for", lambda _: False)
    venue = Mock(side_effect=AssertionError("test order reached a venue"))
    leveraged = Mock(return_value={"ok": True})
    monkeypatch.setattr("forven.exchange.hyperliquid.set_leverage", leveraged)
    monkeypatch.setattr("forven.exchange.risk.is_trading_allowed", lambda: (True, "ok"))
    monkeypatch.setattr("forven.exchange.hyperliquid.market_order", venue)
    monkeypatch.setattr("forven.live_netting.market_order", venue)

    def read(key: str, default: object = None) -> object:
        if key == "forven:settings":
            if isinstance(value, Exception):
                raise value
            return {"paper_test_mode_enabled": leveraged.called if value == "late" else value}
        return default

    monkeypatch.setattr(scanner, "kv_get", read)
    with pytest.raises(scanner.LiveOpenRefused, match="paper test"):
        scanner._execute_direct("open", "T001", "S001", "ETH", "long", 0.05, 100, stop_loss=95)
    venue.assert_not_called()
    assert leveraged.call_count == int(value == "late")


@pytest.mark.parametrize("mode", ["paper", "live"])
def test_kernel_keeps_existing_exits_in_their_own_lane_and_rejects_new_wallet_entries(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    from forven.strategies.paper_reconcile import ReconcileAction
    from tests.test_scanner_kernel_walk_cache import STRAT_ID, _setup

    _, strategy, _ = _setup(monkeypatch)
    strategy.update(stage="live_graduated", paper_test_simulation=True)
    monkeypatch.setattr("forven.config.get_execution_mode", lambda: mode)
    monkeypatch.setattr(scanner, "_live_sizing_slice", lambda: (1000, {}))
    monkeypatch.setattr(scanner, "_get_open_trades", lambda _: [_trade("live"), _trade("paper")])
    plan = [
        ReconcileAction("close", "long", "t", recorded={"_row": _trade("live")}),
        ReconcileAction("close", "long", "u", recorded={"_row": _trade("paper")}),
        ReconcileAction("refresh", "long", "v", recorded={"_row": _trade("live")}),
        ReconcileAction("open", "long", "w", position={"entry_price": 102, "size_fraction": .1}),
    ]
    monkeypatch.setattr("forven.strategies.paper_reconcile.reconcile", lambda *args, **kwargs: plan)
    venue, local, protection, opened = Mock(return_value="venue"), Mock(return_value="local"), Mock(), Mock()
    monkeypatch.setattr(scanner, "_kernel_close_live_trade", venue)
    monkeypatch.setattr(scanner, "_kernel_close_paper_trade", local)
    monkeypatch.setattr(scanner, "_kernel_refresh_live_trade", protection)
    monkeypatch.setattr(scanner, "_kernel_open_live_trade", opened)
    monkeypatch.setattr(scanner, "_kernel_open_paper_trade", opened)
    outcome = scanner.manage_positions_via_kernel(STRAT_ID, strategy, account_equity=1000, execution_type="live")
    assert outcome and "local" in outcome
    assert local.call_count == 1 and local.call_args.args[2].recorded["_row"]["id"] == "t-paper"
    assert venue.call_count == protection.call_count == int(mode == "live")
    if mode == "live":
        assert venue.call_args.args[2].recorded["_row"]["id"] == "t-live"
    opened.assert_not_called()


@pytest.mark.parametrize("testnet", [True, False])
def test_explicit_legacy_paper_route_is_limited_to_testnet(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, testnet: bool,
) -> None:
    db.kv_set("forven:settings", {"paper_test_mode_enabled": False, "paper_stage_local_execution_only": False})
    monkeypatch.setattr(scanner, "_resolve_hyperliquid_testnet", lambda: testnet)
    monkeypatch.setattr(scanner, "_get_open_trades", lambda _: [])
    monkeypatch.setattr(scanner, "can_open", lambda **kwargs: (True, .01, "ok"))
    monkeypatch.setattr(scanner, "_open_trade_db", lambda *args, **kwargs: "T-PAPER")
    monkeypatch.setattr(scanner, "register", Mock())
    submitted, filled = Mock(return_value={}), Mock()
    monkeypatch.setattr(scanner, "_execute_direct", submitted)
    monkeypatch.setattr(scanner, "_update_trade_fill", filled)
    scanner.manage_positions(
        "S00001", {"asset": "ETH", "stage": "paper", "params": {
            "risk_pct": .01, "leverage": 1., "stop_loss_pct": 2., "take_profit_pct": 4.,
        }}, {"price": 102, "entry_signal": True}, account_equity=1_000,
    )
    if testnet:
        submitted.assert_called_once()
        assert submitted.call_args.kwargs["testnet_only"] is True
        filled.assert_not_called()
    else:
        submitted.assert_not_called()
        assert filled.call_args.kwargs["fill_kind"] == "entry"


@pytest.mark.parametrize("changes_after_leverage", [False, True])
def test_paper_submission_refuses_changed_credentials_before_order(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, changes_after_leverage: bool,
) -> None:
    leverage = Mock(return_value={})
    venue = Mock(side_effect=AssertionError("paper order reached mainnet"))
    monkeypatch.setattr(scanner, "_resolve_hyperliquid_testnet", lambda: changes_after_leverage and not leverage.called)
    monkeypatch.setattr(scanner, "_resolve_trade_vault_address", lambda *args, **kwargs: None)
    monkeypatch.setattr("forven.live_netting.active_for", lambda _: False)
    monkeypatch.setattr("forven.exchange.risk.is_trading_allowed", lambda: (True, "ok"))
    monkeypatch.setattr("forven.exchange.hyperliquid.set_leverage", leverage)
    monkeypatch.setattr("forven.exchange.hyperliquid.market_order", venue)
    monkeypatch.setattr("forven.live_netting.market_order", venue)
    with pytest.raises(scanner.LiveOpenRefused, match="testnet"):
        scanner._execute_direct("open", "T001", "S001", "ETH", "long", .05, 100, stop_loss=95, testnet_only=True)
    assert leverage.call_count == int(changes_after_leverage)
    venue.assert_not_called()
