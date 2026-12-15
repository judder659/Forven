"""Settings reads and writes must agree with the running trading engine."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi import HTTPException

from forven import api_core, config, db
from tests.test_paper_control import _insert_live_trade

ACCOUNT = "0x" + "ab" * 20
OTHER = "0x" + "ce" * 20


@pytest.mark.parametrize(("engine", "old"), [("live", "paper"), ("paper", "live")])
def test_settings_reads_enforced_execution_mode_without_mutating_storage(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, engine: str, old: str
) -> None:
    db.kv_set("forven:settings", {"trading_mode": old})
    monkeypatch.setattr(config, "get_execution_mode", lambda: engine)
    assert api_core.get_settings()["trading_mode"] == engine
    assert db.kv_get("forven:settings") == {"trading_mode": old}
    result = api_core.put_settings_section("risk", {"max_daily_loss_pct": 4.0})
    assert result["trading_mode"] == engine
    assert db.kv_get("forven:settings")["trading_mode"] == old


def test_env_override_must_not_report_a_successful_mode_change(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FORVEN_EXECUTION_MODE", "live")
    before = config.load_config()
    with pytest.raises(HTTPException) as e:
        api_core.put_settings_section("trading-mode", {"trading_mode": "paper"})
    assert e.value.status_code == 409
    assert "FORVEN_EXECUTION_MODE" in e.value.detail
    assert config.load_config() == before


def test_ops_must_not_confirm_a_switch_overridden_by_the_environment(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.control_plane import ExecutionModeBody, post_execution_mode

    monkeypatch.setenv("FORVEN_EXECUTION_MODE", "live")
    with pytest.raises(HTTPException) as e:
        post_execution_mode(ExecutionModeBody(mode="paper", confirm=True))
    assert e.value.status_code == 409
    assert config.get_execution_mode() == "live"


@pytest.mark.parametrize("edit", [
    {"actual_wallet_address": OTHER}, {"wallet_address": ""}, {"hyperliquid_wallet": OTHER},
    {"use_testnet": False}, {"hyperliquid_testnet": False},
])
def test_unsettled_orders_lock_the_original_venue(forven_db: Path, edit: dict) -> None:
    before = {"hyperliquid_wallet": ACCOUNT, "hyperliquid_testnet": True}
    db.kv_set("forven:settings", before)
    _insert_live_trade("T_PENDING")
    with db.get_db() as conn:
        conn.execute("UPDATE trades SET signal_data = ?", ('{"entry_finalization_state":"order_pending"}',))
    with pytest.raises(HTTPException) as e:
        api_core.put_settings_section("hyperliquid", edit)
    assert e.value.status_code == 409
    assert "reconcil" in e.value.detail.lower()
    assert ACCOUNT not in e.value.detail
    assert db.kv_get("forven:settings") == before


@pytest.mark.parametrize("edit", [
    {"live_books_enabled": False},
    {"hyperliquid_short_book_address": OTHER, "max_daily_loss_pct": 4.0},
    {"hyperliquid_short_book_address": ""},
])
def test_direction_book_refusal_rejects_the_entire_save(
    forven_db: Path, edit: dict, caplog: pytest.LogCaptureFixture
) -> None:
    before = {"live_books_enabled": True, "hyperliquid_short_book_address": ACCOUNT}
    db.kv_set("forven:settings", before)
    _insert_live_trade("T_SHORT", direction="short", book="short")
    with pytest.raises(HTTPException) as e:
        api_core.put_settings_section("risk", edit)
    assert e.value.status_code == 409
    assert db.kv_get("forven:settings") == before
    assert ACCOUNT not in caplog.text


def test_reset_cannot_silently_move_open_positions_to_testnet(forven_db: Path) -> None:
    before = {"hyperliquid_wallet": ACCOUNT, "hyperliquid_testnet": False}
    db.kv_set("forven:settings", before)
    _insert_live_trade("T_OPEN")
    with pytest.raises(HTTPException) as e:
        api_core.post_settings_reset()
    assert e.value.status_code == 409
    assert db.kv_get("forven:settings") == before


def test_an_unreadable_ledger_does_not_grant_a_routing_change(forven_db: Path) -> None:
    with db.get_db() as conn:
        conn.execute("ALTER TABLE trades RENAME TO trades_unavailable")
    with pytest.raises(HTTPException) as e:
        api_core.put_settings_section("hyperliquid", {"use_testnet": False})
    assert e.value.status_code == 503
    assert isinstance(e.value.__cause__, sqlite3.Error)


def test_pending_recovery_protects_missing_local_positions(forven_db: Path) -> None:
    db.kv_set("daemon_state", {"recovery_active": True, "recovery_requires_operator": True})
    with pytest.raises(HTTPException) as e:
        api_core.put_settings_section("hyperliquid", {"use_testnet": False})
    assert e.value.status_code == 409


def test_matching_wallet_and_unrelated_risk_changes_remain_available(forven_db: Path) -> None:
    db.kv_set("forven:settings", {"hyperliquid_wallet": ACCOUNT})
    _insert_live_trade("T_UNCHANGED")
    api_core.put_settings_section("hyperliquid", {"wallet_address": ACCOUNT.upper()})
    assert api_core.put_settings_section("risk", {"max_daily_loss_pct": 4})["max_daily_loss_pct"] == 4


def test_paper_activity_does_not_block_exchange_setup(forven_db: Path) -> None:
    _insert_live_trade("T_SIM")
    with db.get_db() as conn:
        conn.execute("UPDATE trades SET execution_type='paper'")
    result = api_core.put_settings_section("hyperliquid", {"wallet_address": ACCOUNT})
    assert result["hyperliquid_wallet"] == ACCOUNT


@pytest.mark.parametrize("new_secret", ["", "0x" + "0f" * 32], ids=["clear", "replace"])
def test_cannot_retarget_an_implicit_owner_via_a_signing_key(
    forven_db: Path, new_secret: str
) -> None:
    api_core.put_settings_section("hyperliquid", {"private_key": "0x" + "01" * 32})
    before = api_core._load_settings_secrets()
    _insert_live_trade("T_LEGACY")
    with pytest.raises(HTTPException) as e:
        api_core.put_settings_section("hyperliquid", {"private_key": new_secret})
    assert e.value.status_code == 409
    assert api_core._load_settings_secrets() == before


def test_unsettled_account_reservation_survives_a_missing_trade_row(forven_db: Path) -> None:
    from forven.exchange.risk import register

    register("T_WAIT", "BTC", "long", "S_TEST", 0.01, 100.0, execution_type="live", book="long")
    with pytest.raises(HTTPException) as e:
        api_core.put_settings_section("risk", {"hyperliquid_long_book_address": OTHER})
    assert e.value.status_code == 409
    with pytest.raises(HTTPException) as e:
        api_core.put_settings_section("hyperliquid", {"use_testnet": False})
    assert e.value.status_code == 409


def test_invalid_mode_cannot_be_reported_as_paper(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "get_execution_mode", lambda: "invalid")
    with pytest.raises(HTTPException) as e:
        api_core.get_settings()
    assert e.value.status_code == 503


@pytest.mark.parametrize("source", ["other_network", "open", "account", "env", "key_unreadable", "signer"])
def test_recovery_key_setup_must_not_replace_an_unknown_live_route(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, source: str,
) -> None:
    state = {
        "recovery_active": True, "recovery_requires_operator": True, "recovery_status": "blocked",
        "recovery_network": "mainnet" if source == "other_network" else "testnet",
    }
    if source == "open":
        _insert_live_trade("T_RESTORE")
    if source == "account":
        state["account"] = {"account_scope": "known", "network": "testnet"}
    if source == "signer":
        db.kv_set("forven:settings", {"hyperliquid_api_address": ACCOUNT})

    def credentials() -> dict:
        if source == "key_unreadable":
            raise ValueError("unreadable")
        return {"HL_WALLET_ADDRESS": ACCOUNT} if source == "env" else {}

    monkeypatch.setattr("forven.exchange.hyperliquid._get_creds", credentials)
    db.kv_set("daemon_state", state)
    before = db.kv_get("forven:settings")
    with pytest.raises(HTTPException) as e:
        api_core.put_settings_section("hyperliquid", {"api_secret_key": "0x" + "2" * 64, "use_testnet": True})
    assert e.value.status_code == 409
    assert db.kv_get("daemon_state") == state
    assert db.kv_get("forven:settings") == before
    assert not api_core._load_settings_secrets().get("hyperliquid_private_key")


@pytest.mark.parametrize("old_route", ["legacy", "env", "pending", "decryption_key", "explicit_signer"])
def test_testnet_preference_does_not_mask_a_route_in_recovery(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, old_route: str,
) -> None:
    db.kv_set("forven:settings", {"hyperliquid_testnet": True})
    state = {
        "recovery_active": True, "recovery_requires_operator": True,
        "recovery_status": "blocked", "recovery_network": "testnet",
    }
    data = {"api_secret_key": "0x" + "2" * 64}
    monkeypatch.setattr("forven.exchange.hyperliquid._get_creds_path", lambda: str(tmp_path))
    if old_route == "legacy":
        (tmp_path / "settings.json").write_text("{}", encoding="utf-8")
    elif old_route == "env":
        monkeypatch.setenv("HL_WALLET_ADDRESS", ACCOUNT)
    elif old_route == "pending":
        state["recovery_open_order_count"] = 1
    elif old_route == "decryption_key":
        def unreadable() -> dict:
            raise FileNotFoundError("Encryption key not found")

        monkeypatch.setattr("forven.exchange.hyperliquid._get_creds", unreadable)
    else:
        data["api_address"] = ACCOUNT
    db.kv_set("daemon_state", state)
    with pytest.raises(HTTPException) as exc:
        api_core.put_settings_section("hyperliquid", data)
    assert exc.value.status_code == 409
    assert db.kv_get("daemon_state") == state
    assert not api_core._load_settings_secrets().get("hyperliquid_private_key")


def test_first_local_testnet_key_does_not_unlock_an_operator_hold(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    state = {
        "recovery_active": True, "recovery_requires_operator": True,
        "recovery_status": "blocked", "recovery_network": "testnet",
    }
    monkeypatch.setattr("forven.exchange.hyperliquid._get_creds_path", lambda: str(tmp_path))
    db.kv_set("daemon_state", state)
    db.kv_set("forven:settings", {"hyperliquid_testnet": True})
    saved = api_core.put_settings_section("hyperliquid", {"api_secret_key": "0x" + "2" * 64})
    assert saved["hyperliquid_has_key"] is True
    assert saved["hyperliquid_testnet"] is True
    assert db.kv_get("daemon_state") == state
