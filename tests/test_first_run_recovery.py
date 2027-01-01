"""Saving a default network preference must not connect a fresh paper profile."""

from pathlib import Path
from unittest.mock import Mock

import pytest

from forven import api_core, daemon, db
from forven.exchange import hyperliquid


@pytest.fixture
def empty_paper(forven_db: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setattr(daemon, "get_execution_mode", lambda: "paper")
    for key in (
        "FORVEN_ALLOW_MAINNET", "FORVEN_HL_WALLET_ADDRESS", "FORVEN_HL_API_KEY", "FORVEN_HL_API_SECRET",
        "HL_WALLET_ADDRESS", "HL_API_KEY", "HL_API_SECRET", "FORVEN_HL_CREDS_PATH",
    ):
        monkeypatch.delenv(key, raising=False)
    legacy = tmp_path / "private-legacy"
    monkeypatch.setattr(hyperliquid, "_get_creds_path", lambda: str(legacy))
    return legacy


@pytest.fixture
def paper_install(empty_paper: Path) -> Path:
    # Older installations have a stored default, even without a wallet.
    db.kv_set("forven:settings", {"hyperliquid_testnet": True})
    api_core.seed_default_research_settings()
    assert db.kv_get("forven:settings")["hyperliquid_testnet"] is True
    assert daemon._get_creds() == {"USE_TESTNET": "true"}
    return empty_paper


def test_empty_install_keeps_the_default_without_selecting_a_wallet_source(
    empty_paper: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    api_core.seed_default_research_settings()
    assert "hyperliquid_testnet" not in db.kv_get("forven:settings")
    assert api_core.get_settings()["hyperliquid_testnet"] is True
    daemon.mark_boot_recovery_pending()
    result = daemon.run_startup_recovery_preflight(db.kv_get("daemon_state"))
    assert result["recovery_status"] == "skipped_no_credentials"
    assert result["recovery_active"] is False
    monkeypatch.setenv("FORVEN_HL_WALLET_ADDRESS", "configured-externally")
    monkeypatch.setenv("FORVEN_HL_USE_TESTNET", "false")
    api_core.seed_default_research_settings()
    assert daemon._get_creds()["HL_WALLET_ADDRESS"] == "configured-externally"
    assert daemon._get_testnet() is False


@pytest.mark.parametrize("evidence", ["open_trade", "live_bot", "position", "order", "unreadable_legacy"])
def test_lost_credentials_cannot_release_exchange_exposure(empty_paper: Path, evidence: str) -> None:
    api_core.seed_default_research_settings()
    state = {}
    if evidence == "open_trade":
        with db.get_db() as conn:
            conn.execute(
                """INSERT INTO trades
                    (id,strategy_id,strategy,asset,direction,size,entry_price,status,execution_type)
                    VALUES ('order','s','strategy','BTC','long',1,100,'OPEN','live')"""
            )
    elif evidence == "live_bot":
        with db.get_db() as conn:
            conn.execute("INSERT INTO bot_configs (id,name,model,execution_mode) VALUES ('b','Bot','local','live')")
    elif evidence == "unreadable_legacy":
        empty_paper.mkdir()
        (empty_paper / "settings.json").write_text("{", encoding="utf-8")
    else:
        state["recovery_position_count" if evidence == "position" else "recovery_open_order_count"] = 1
    db.kv_set("daemon_state", state)
    daemon.mark_boot_recovery_pending()
    daemon.clear_boot_recovery_pending()
    assert db.kv_get("daemon_state")["recovery_active"] is True
    result = daemon.run_startup_recovery_preflight(db.kv_get("daemon_state"))
    assert result["recovery_active"] is True
    assert result["recovery_requires_operator"] is True
    for key, count in state.items():
        assert result[key] == count


@pytest.mark.asyncio
@pytest.mark.parametrize("open_orders", [0, 1])
async def test_periodic_reconciliation_distinguishes_missing_credentials_from_an_empty_profile(
    empty_paper: Path, monkeypatch: pytest.MonkeyPatch, open_orders: int,
) -> None:
    async def offline(name: str, *_args: object, **_kwargs: object) -> dict:
        assert name != "daemon.reconcile_all_books"
        return {}

    api_core.seed_default_research_settings()
    monkeypatch.setattr(daemon, "_persist_daemon_state", lambda state: state)
    monkeypatch.setattr(daemon, "_to_thread_with_timeout", offline)
    state = {"recovery_status": "ok", "recovery_active": False, "recovery_open_order_count": open_orders}
    await daemon._run_tick(state, {"BTC": 100.0}, "ws", [0.0])
    assert state["recovery_open_order_count"] == open_orders
    assert state["recovery_active"] is bool(open_orders)
    assert state["recovery_requires_operator"] is bool(open_orders)
    assert state["last_reconcile_status"] == ("error" if open_orders else "skipped_no_credentials")


@pytest.mark.parametrize("via_api", [False, True])
@pytest.mark.parametrize("field", ["recovery_open_order_count", "recovery_position_count", "new_trade"])
def test_restart_with_missing_wallet_keeps_the_last_exposed_network(
    empty_paper: Path, monkeypatch: pytest.MonkeyPatch, via_api: bool, field: str,
) -> None:
    api_core.seed_default_research_settings()
    before = {"recovery_status": "ok", "recovery_active": False, "recovery_network": "mainnet"}
    if field == "new_trade":
        from tests.test_paper_control import _insert_live_trade

        with monkeypatch.context() as configured:
            configured.setenv("FORVEN_HL_WALLET_ADDRESS", "0x" + "a" * 40)
            configured.setenv("FORVEN_HL_USE_TESTNET", "false")
            before["last_reconcile_scope"] = daemon.account_scope(False)
            assert before["last_reconcile_scope"]
        _insert_live_trade("T_AFTER_RECONCILE")
    else:
        before[field] = 1
    db.kv_set("daemon_state", before)
    if via_api:
        daemon.mark_boot_recovery_pending()
    state = daemon._default_recovery_state()
    daemon._begin_owner_recovery(state)
    read = Mock(side_effect=AssertionError("Never query the fallback network"))
    monkeypatch.setattr(daemon, "get_positions", read)
    result = daemon.run_startup_recovery_preflight(state)
    assert result["recovery_active"] and result["recovery_requires_operator"]
    assert result["recovery_network"] == "mainnet"
    if field == "new_trade":
        assert state["recovery_account_scope"] == before["last_reconcile_scope"]
    else:
        assert result[field] == 1
    read.assert_not_called()

    monkeypatch.setenv("FORVEN_HL_WALLET_ADDRESS", "0x" + "a" * 40)
    monkeypatch.setenv("FORVEN_HL_USE_TESTNET", "false")
    read.side_effect = None
    positions = [{"position": {"coin": "BTC", "szi": "1"}}] if field == "new_trade" else []
    read.return_value = {"positions": positions}
    monkeypatch.setattr(daemon, "get_open_orders", lambda **kwargs: [])
    monkeypatch.setattr(daemon, "get_account_value", lambda **kwargs: None)
    monkeypatch.setattr(daemon, "sync_from_trades", lambda: None)
    monkeypatch.setattr(daemon, "_count_sub_account_holdings", lambda _: (0, 0))
    monkeypatch.setattr(daemon, "reconcile_all_books", lambda **kwargs: {
        "testnet": False, "synced": True, "discrepancies": [], "exchange_open": len(positions),
    })
    result = daemon.run_startup_recovery_preflight(state)
    read.assert_called_once_with(testnet=False)
    assert result["recovery_network"] == "mainnet"
    assert result["recovery_position_count"] == len(positions)
    assert result["recovery_open_order_count"] == 0
    assert not result["recovery_active"]


@pytest.mark.parametrize("testnet", [True, False])
@pytest.mark.parametrize("aligned", [True, False])
def test_restart_keeps_last_verified_wallet_when_the_original_account_is_missing(
    empty_paper: Path, monkeypatch: pytest.MonkeyPatch, testnet: bool, aligned: bool,
) -> None:
    monkeypatch.setenv("FORVEN_HL_WALLET_ADDRESS", "0x" + "a" * 40)
    monkeypatch.setenv("FORVEN_HL_USE_TESTNET", str(testnet).lower())
    original = daemon.account_scope(testnet)
    assert original
    monkeypatch.setattr(daemon, "get_positions", lambda **_: {"positions": [{"szi": "1"}]})
    monkeypatch.setattr(daemon, "get_open_orders", lambda **_: [{"oid": 1}])
    monkeypatch.setattr(daemon, "get_account_value", lambda **_: None)
    monkeypatch.setattr(daemon, "sync_from_trades", lambda: None)
    monkeypatch.setattr(daemon, "_count_sub_account_holdings", lambda _: (0, 0))
    monkeypatch.setattr(daemon, "reconcile_all_books", lambda **_: {
        "testnet": testnet, "synced": aligned, "exchange_open": 1,
        "discrepancies": [] if aligned else [{"issue": "unmatched"}],
    })
    before = daemon._default_recovery_state()
    daemon.run_startup_recovery_preflight(before)
    assert before["recovery_active"] is not aligned
    db.kv_set("daemon_state", before)
    monkeypatch.setenv("FORVEN_HL_WALLET_ADDRESS", "0x" + "b" * 40)
    assert daemon.account_scope(testnet) != original
    daemon.mark_boot_recovery_pending()
    read = Mock(side_effect=AssertionError("A different wallet cannot clear existing exposure"))
    monkeypatch.setattr(daemon, "get_positions", read)
    state = daemon._default_recovery_state()
    daemon._begin_owner_recovery(state)
    result = daemon.run_startup_recovery_preflight(state)
    read.assert_not_called()
    assert result["recovery_active"] and result["recovery_requires_operator"]
    assert result["recovery_open_order_count"] == result["recovery_position_count"] == 1
    assert state["recovery_account_scope"] == original
    assert "last_reconcile_scope" not in state


@pytest.mark.asyncio
@pytest.mark.parametrize("new_network", ["true", "false"])
@pytest.mark.parametrize("recorded", [True, False])
async def test_periodic_reconciliation_cannot_use_another_route_to_clear_prior_exposure(
    empty_paper: Path, monkeypatch: pytest.MonkeyPatch, new_network: str, recorded: bool,
) -> None:
    if not recorded:
        from tests.test_paper_control import _insert_live_trade

        _insert_live_trade("T_AFTER_RECONCILE")

    state = {
        "recovery_network": "mainnet", "recovery_position_count": int(recorded), "recovery_status": "ok",
        "last_reconcile_scope": "previous-wallet",
    }
    monkeypatch.setenv("FORVEN_HL_WALLET_ADDRESS", "0x" + "b" * 40)
    monkeypatch.setenv("FORVEN_HL_USE_TESTNET", new_network)
    monkeypatch.setattr(daemon, "_persist_daemon_state", lambda state: state)

    async def read(name: str, *_args: object, **_kwargs: object) -> dict:
        if name == "daemon.reconcile_all_books":
            pytest.fail("A different exchange account cannot reconcile an existing position.")
        return {}

    monkeypatch.setattr(daemon, "_to_thread_with_timeout", read)
    await daemon._run_tick(state, {"BTC": 100.0}, "ws", [0.0])
    assert state["recovery_active"] and state["recovery_requires_operator"]
    assert state["recovery_network"] == "mainnet" and state["recovery_position_count"] == int(recorded)
    assert state["recovery_account_scope"] == "previous-wallet"
    assert "last_reconcile_scope" not in state


def test_first_real_api_boot_does_not_require_an_exchange_for_local_paper(
    paper_install: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshots = Mock(side_effect=AssertionError("An empty paper account must not attempt venue reads"))
    monkeypatch.setattr(daemon, "get_positions", snapshots)
    before = db.kv_get("forven:settings")
    daemon.mark_boot_recovery_pending()
    result = daemon.run_startup_recovery_preflight(db.kv_get("daemon_state"))
    assert result["recovery_status"] == "skipped_no_credentials"
    assert result["recovery_active"] is False
    assert result["recovery_requires_operator"] is False
    snapshots.assert_not_called()
    assert db.kv_get("forven:settings") == before


def test_null_network_on_empty_paper_profile_means_no_preference(empty_paper: Path) -> None:
    db.kv_set("forven:settings", {"hyperliquid_testnet": None})
    api_core.seed_default_research_settings()
    state = daemon._default_recovery_state()
    daemon._begin_owner_recovery(state)
    daemon.run_startup_recovery_preflight(state)
    assert state["recovery_status"] == "skipped_no_credentials"
    assert not state["recovery_active"]
    assert db.kv_get("forven:settings").get("hyperliquid_testnet") is None


@pytest.mark.parametrize("selection", ["true", "false"])
@pytest.mark.parametrize("initial", [None, "unknown"])
def test_live_override_without_an_explicit_wallet_network_needs_review_before_new_entries(
    empty_paper: Path, monkeypatch: pytest.MonkeyPatch, selection: str, initial: str | None,
) -> None:
    from fastapi import HTTPException

    from forven.api_domains.trading import manual_reconciliation
    from forven.exchange import risk

    monkeypatch.setattr(daemon, "get_execution_mode", lambda: "live")
    monkeypatch.setenv("FORVEN_EXECUTION_MODE", "live")
    monkeypatch.setenv("FORVEN_HL_WALLET_ADDRESS", "0x" + "a" * 40)
    monkeypatch.delenv("FORVEN_HL_USE_TESTNET", raising=False)
    monkeypatch.delenv("USE_TESTNET", raising=False)
    if initial:
        monkeypatch.setenv("FORVEN_HL_USE_TESTNET", initial)
    api_core.seed_default_research_settings()
    read = Mock(return_value={"positions": []})
    monkeypatch.setattr(daemon, "get_positions", read)
    monkeypatch.setattr(daemon, "get_open_orders", lambda **kwargs: [])
    monkeypatch.setattr(daemon, "get_account_value", lambda **kwargs: None)
    monkeypatch.setattr(daemon, "sync_from_trades", lambda: None)
    monkeypatch.setattr(daemon, "_count_sub_account_holdings", lambda _: (0, 0))
    monkeypatch.setattr(daemon, "reconcile_all_books", lambda **kwargs: {
        "testnet": kwargs["testnet"], "synced": True, "discrepancies": [], "exchange_open": 0,
    })
    daemon.mark_boot_recovery_pending()
    state = db.kv_get("daemon_state")
    result = daemon.run_startup_recovery_preflight(state)
    db.kv_set("daemon_state", state)
    read.assert_not_called()
    assert result["recovery_active"] and result["recovery_requires_operator"]
    assert result["recovery_network"] is None
    allowed, reason = risk.is_trading_allowed()
    assert not allowed and "FORVEN_HL_USE_TESTNET" in reason
    with pytest.raises(HTTPException) as exc:
        with manual_reconciliation():
            pytest.fail("Reconciliation cannot choose a default on the operator's behalf.")
    assert exc.value.status_code in (409, 503)

    monkeypatch.setenv("FORVEN_HL_USE_TESTNET", selection)
    successor = daemon._default_recovery_state()
    daemon._begin_owner_recovery(successor)
    result = daemon.run_startup_recovery_preflight(successor)
    read.assert_called_once_with(testnet=selection == "true")
    assert result["recovery_network"] == ("testnet" if selection == "true" else "mainnet")
    assert not result["recovery_active"]
    assert "hyperliquid_testnet" not in db.kv_get("forven:settings")


@pytest.mark.parametrize("kind", [
    "wallet", "signer", "private_key", "mainnet", "live_mode", "legacy", "environment",
    "live_trade", "live_reservation", "selected_book", "live_bot", "live_strategy", "mainnet_armed",
])
def test_a_profile_with_any_venue_or_position_evidence_still_requires_recovery(
    paper_install: Path, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    raw = db.kv_get("forven:settings")
    if kind == "wallet":
        raw["hyperliquid_wallet"] = "configured-wallet"
    elif kind == "signer":
        raw["hyperliquid_api_address"] = "configured-signer"
    elif kind == "private_key":
        raw["hyperliquid_has_key"] = True
    elif kind == "mainnet":
        raw["hyperliquid_testnet"] = False
    elif kind == "live_mode":
        monkeypatch.setattr(daemon, "get_execution_mode", lambda: "live")
    elif kind == "legacy":
        paper_install.mkdir()
        (paper_install / "settings.json").write_text("{}", encoding="utf-8")
    elif kind == "environment":
        monkeypatch.setenv("FORVEN_HL_WALLET_ADDRESS", "unselected-wallet")
    elif kind == "live_trade":
        with db.get_db() as conn:
            conn.execute(
                """INSERT INTO trades
                    (id,strategy_id,strategy,asset,direction,size,entry_price,status,execution_type)
                    VALUES ('order','s','strategy','BTC','long',1,100,'OPEN','live')"""
            )
    elif kind == "live_reservation":
        with db.get_db() as conn:
            conn.execute(
                """INSERT INTO portfolio_positions
                    (trade_id,strategy,asset,direction,risk_pct,entry_price,execution_type)
                    VALUES ('reservation','strategy','BTC','long',0.01,100,'live')"""
            )
    elif kind == "selected_book":
        raw["live_books_enabled"] = True
    elif kind == "mainnet_armed":
        monkeypatch.setenv("FORVEN_ALLOW_MAINNET", "true")
    elif kind == "live_bot":
        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO bot_configs (id,name,model,execution_mode) VALUES ('bot','Bot','local','live')"
            )
    elif kind == "live_strategy":
        with db.get_db() as conn:
            conn.execute("INSERT INTO strategies (id,name,stage) VALUES ('s','Strategy','live_graduated')")
    db.kv_set("forven:settings", raw)
    assert daemon._exchange_credentials_status()[0] is True
    if kind in {"environment", "legacy"}:
        assert daemon._get_creds() == {"USE_TESTNET": "true"}
    assert db.kv_get("forven:settings") == raw


def test_paper_network_preference_never_drops_an_existing_reconciliation_hold(
    paper_install: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshots = Mock(side_effect=ValueError("No verified wallet"))
    monkeypatch.setattr(daemon, "get_positions", snapshots)
    held = {
        "recovery_active": True, "recovery_status": "blocked", "recovery_requires_operator": True,
        "recovery_network": "testnet", "recovery_discrepancy_count": 2,
    }
    result = daemon.run_startup_recovery_preflight(held)
    assert result["recovery_active"] is True
    assert result["recovery_requires_operator"] is True
    assert result["recovery_discrepancy_count"] == 2
