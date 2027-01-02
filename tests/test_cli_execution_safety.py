"""The CLI reports the actual exchange network without placing an order."""

from pathlib import Path
from typing import Any

from click.testing import CliRunner
import pytest

from forven import config, db
from forven.cli import cli
from forven.exchange import hyperliquid as hl, risk
from forven.exchange.entry_guard import account_tag

_FAKE_DIAGNOSTIC = "sample-sensitive-value"
_PRIMARY = "0x" + "1" * 40


@pytest.fixture
def runner(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> CliRunner:
    monkeypatch.setenv("FORVEN_EXECUTION_MODE", "paper")
    monkeypatch.delenv("FORVEN_ALLOW_MAINNET", raising=False)
    monkeypatch.setattr(hl, "_get_creds", lambda: {"USE_TESTNET": "true"})
    for name in ("get_positions", "get_account_value", "get_exchange", "_get_account_info_client"):
        monkeypatch.setattr(hl, name, lambda *a, **k: pytest.fail("Unexpected exchange read"))
    monkeypatch.setattr(risk, "reconcile_all_books", lambda **k: pytest.fail("Unexpected reconcile"))
    return CliRunner()


@pytest.mark.parametrize("requested", ["live", "foo"])
def test_unsupported_execution_mode_never_prompts_or_writes(
    runner: CliRunner, monkeypatch: pytest.MonkeyPatch, requested: str,
) -> None:
    monkeypatch.setattr(config, "set_execution_mode", lambda _: pytest.fail("Unexpected mode change"))
    result = runner.invoke(cli, ["execution", "mode", requested], input="y\n")
    assert result.exit_code == 1
    assert "only" in result.output.lower() and "paper" in result.output.lower()
    assert "execution-trader" not in result.output and "enable live" not in result.output


def test_paper_override_cannot_be_reported_as_a_success(
    runner: CliRunner, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FORVEN_EXECUTION_MODE", "live")
    monkeypatch.setattr(config, "set_execution_mode", lambda _: pytest.fail("Must not replace operator settings"))
    result = runner.invoke(cli, ["execution", "mode", "paper"])
    assert result.exit_code == 1
    assert "FORVEN_EXECUTION_MODE" in result.output and "Paper" in result.output


def test_paper_mode_cannot_hide_mainnet_access(
    runner: CliRunner, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FORVEN_ALLOW_MAINNET", "true")
    monkeypatch.setattr(hl, "_get_creds", lambda: {"HL_WALLET_ADDRESS": _PRIMARY, "USE_TESTNET": "false"})
    result = runner.invoke(cli, ["execution", "mode"])
    assert result.exit_code == 0, result.output
    assert "PAPER" in result.output and "MAINNET" in result.output and "real funds" in result.output
    assert "local" in result.output and "live strategies" in result.output
    assert "TESTNET" not in result.output
    assert _PRIMARY not in result.output
    assert db.kv_get("forven:mainnet:armed_since", None) is None


def test_first_run_status_stays_offline(runner: CliRunner) -> None:
    result = runner.invoke(cli, ["execution", "status"])
    assert result.exit_code == 0, result.output
    assert "PAPER" in result.output and "TESTNET" in result.output
    assert "Settings" in result.output and "No wallet" in result.output
    assert "No open positions" not in result.output


@pytest.mark.parametrize("testnet", [True, False])
def test_status_uses_connected_balance_verified_network_and_named_wallets(
    runner: CliRunner, monkeypatch: pytest.MonkeyPatch, testnet: bool,
) -> None:
    from forven.exchange import books

    flags: list[dict[str, Any]] = []
    named = "0x" + "2" * 40
    monkeypatch.setattr(books, "named_wallets", lambda *_: {"swing": named})
    monkeypatch.setattr(hl, "_get_creds", lambda: {"HL_WALLET_ADDRESS": _PRIMARY, "USE_TESTNET": testnet})
    def positions(**kwargs: object) -> dict:
        flags.append(kwargs)
        return {"positions": [{"position": {"coin": "BTC", "szi": "0.3", "entryPx": "31000", "unrealizedPnl": "4"}}]}
    def balance(**kwargs: object) -> dict:
        flags.append(kwargs)
        return {"source": "exchange", "accountValue": 240, "totalMarginUsed": 4, "withdrawable": 221, "totalRawUsd": 242}
    monkeypatch.setattr(hl, "get_positions", positions)
    monkeypatch.setattr(hl, "get_account_value", balance)
    db.kv_set("daemon_state", {"recovery_active": True, "recovery_requires_operator": True})
    result = runner.invoke(cli, ["execution", "status"])
    assert result.exit_code == 0, result.output
    assert ("TESTNET" if testnet else "MAINNET") in result.output
    assert "Recovery" in result.output and "Live Trades" in result.output
    assert "BTC" in result.output and "swing" in result.output and "$221.00" in result.output
    assert "$242.00" not in result.output
    assert _PRIMARY not in result.output and named not in result.output
    assert account_tag(_PRIMARY) not in result.output and account_tag(named) not in result.output
    assert flags == [
        {"testnet": testnet, "require_connection": True},
        {"testnet": testnet, "account_address": None, "expected_wallet": (testnet, account_tag(_PRIMARY))},
        {"testnet": testnet, "account_address": named, "expected_wallet": (testnet, account_tag(named))},
    ]


@pytest.mark.parametrize("problem", ["paper", "nan", "exception", "missing", "changed"])
def test_partial_status_never_claims_a_verified_empty_account(
    runner: CliRunner, monkeypatch: pytest.MonkeyPatch, problem: str,
) -> None:
    creds = {"HL_WALLET_ADDRESS": _PRIMARY, "USE_TESTNET": "false"}
    monkeypatch.setattr(hl, "_get_creds", lambda: creds)
    def balance(**kwargs: object) -> dict:
        if problem == "exception":
            raise OSError(_FAKE_DIAGNOSTIC)
        return {
            "source": "paper" if problem == "paper" else "exchange", "accountValue": 1000,
            "totalMarginUsed": 0, "withdrawable": float("nan") if problem == "nan" else 999, "totalRawUsd": 999,
        }
    def positions(**kwargs: object) -> dict:
        if problem == "changed":
            creds["HL_WALLET_ADDRESS"] = "0x" + "2" * 40
        return {} if problem == "missing" else {"positions": []}
    monkeypatch.setattr(hl, "get_account_value", balance)
    monkeypatch.setattr(hl, "get_positions", positions)
    result = runner.invoke(cli, ["execution", "status"])
    assert result.exit_code == 1
    assert "Live Trades" in result.output
    assert _FAKE_DIAGNOSTIC not in result.output
    assert "No open positions" not in result.output and "$1,000.00" not in result.output


def test_paper_selection_never_switches_an_active_legacy_network(
    runner: CliRunner, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FORVEN_EXECUTION_MODE")
    config.save_config({"execution_mode": "live", "saved_control": 7})
    db.kv_set("daemon_state", {"recovery_active": True})
    result = runner.invoke(cli, ["execution", "mode", "paper"])
    assert result.exit_code == 1
    assert "account" in result.output
    assert config.load_config() == {"execution_mode": "live", "saved_control": 7}


def test_explicit_paper_selection_retains_local_settings(
    runner: CliRunner, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FORVEN_EXECUTION_MODE")
    config.save_config({"execution_mode": "live", "saved_control": 7})
    result = runner.invoke(cli, ["execution", "mode", "paper"])
    assert result.exit_code == 0, result.output
    assert "PAPER" in result.output
    assert config.load_config() == {"execution_mode": "paper", "saved_control": 7}


def test_credential_error_cannot_fall_back_to_advertising_testnet(
    runner: CliRunner, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unreadable() -> dict:
        raise ValueError(_FAKE_DIAGNOSTIC)
    monkeypatch.setattr(hl, "_get_creds", unreadable)
    result = runner.invoke(cli, ["execution", "mode"])
    assert result.exit_code == 1
    assert "Settings" in result.output and "TESTNET" not in result.output
    assert _FAKE_DIAGNOSTIC not in result.output
