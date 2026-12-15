"""Saving a default network preference must not connect a fresh paper profile."""

from pathlib import Path
from unittest.mock import Mock

import pytest

from forven import api_core, daemon, db
from forven.exchange import hyperliquid


@pytest.fixture
def paper_install(forven_db: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setattr(daemon, "get_execution_mode", lambda: "paper")
    for key in (
        "FORVEN_ALLOW_MAINNET", "FORVEN_HL_WALLET_ADDRESS", "FORVEN_HL_API_KEY", "FORVEN_HL_API_SECRET",
        "HL_WALLET_ADDRESS", "HL_API_KEY", "HL_API_SECRET", "FORVEN_HL_CREDS_PATH",
    ):
        monkeypatch.delenv(key, raising=False)
    legacy = tmp_path / "private-legacy"
    monkeypatch.setattr(hyperliquid, "_get_creds_path", lambda: str(legacy))
    api_core.seed_default_research_settings()
    assert db.kv_get("forven:settings")["hyperliquid_testnet"] is True
    assert daemon._get_creds() == {"USE_TESTNET": "true"}
    return legacy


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
