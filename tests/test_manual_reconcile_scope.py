"""Exercise real recovery state and fake exchange results on a disposable profile."""

from pathlib import Path
from typing import Any

from click.testing import CliRunner
from fastapi import HTTPException
import pytest

from forven import db
from forven.cli import cli
from forven.control_plane import ops
from forven.exchange import risk


def _wallet(*, testnet: bool = False, digit: str = "1") -> None:
    db.kv_set("forven:settings", {"hyperliquid_wallet": "0x" + digit * 40, "hyperliquid_testnet": testnet})


def _held(network: str = "mainnet") -> dict[str, Any]:
    return {
        "recovery_network": network, "recovery_status": "blocked",
        "recovery_discrepancy_count": 2, "recovery_active": True, "recovery_requires_operator": True,
        "recovery_started_at": "2026-11-01T00:00:00Z", "recovery_summary": "Existing position needs review.",
        "unrelated": "preserve",
    }


def _complete(testnet: bool = False) -> dict[str, object]:
    return {"sqlite_open": 2, "exchange_open": 2, "testnet": testnet, "synced": True, "discrepancies": []}


@pytest.fixture
def calls(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    _wallet()
    db.kv_set("daemon_state", _held())
    seen: list[dict] = []
    def reconcile(testnet: bool = True, **kwargs: Any) -> dict:
        seen.append({"testnet": testnet, **kwargs})
        return _complete(testnet)
    monkeypatch.setattr(risk, "sync_from_trades", lambda: 2)
    monkeypatch.setattr(risk, "reconcile_all_books", reconcile)
    return seen


def test_operator_reconcile_verifies_the_selected_mainnet_and_only_then_resolves(
    calls: list[dict],
) -> None:
    result = ops._run_manual_exchange_reconcile()
    assert len(calls) == 1
    assert calls[0]["testnet"] is False and calls[0]["adopt_missing_in_sqlite"] is True
    assert calls[0]["recovery_batch_id"].startswith("manual-")
    assert result["synced"] is True and result["recovery"]["active"] is False
    assert db.kv_get("daemon_state")["unrelated"] == "preserve"
    from forven.daemon import account_scope
    assert db.kv_get("daemon_state")["last_reconcile_scope"] == account_scope(False)
    assert db.kv_get("daemon_state")["last_reconcile_scope"]


@pytest.mark.parametrize("field", ["recovery_open_order_count", "recovery_position_count", "new_trade"])
@pytest.mark.parametrize("switch_network", [False, True])
def test_verified_exposure_cannot_be_cleared_by_reconciling_another_account(
    calls: list[dict], field: str, switch_network: bool,
) -> None:
    from forven.daemon import account_scope

    original = account_scope(False)
    assert original
    before = {
        "recovery_status": "ok", "recovery_active": False, "recovery_network": "mainnet",
        "last_reconcile_scope": original,
    }
    if field == "new_trade":
        from tests.test_paper_control import _insert_live_trade

        _insert_live_trade("T_AFTER_RECONCILE")
    else:
        before[field] = 1
    db.kv_set("daemon_state", before)
    _wallet(testnet=switch_network, digit="2")
    with pytest.raises(HTTPException) as caught:
        ops._run_manual_exchange_reconcile()
    assert caught.value.status_code == 409
    assert calls == []
    assert db.kv_get("daemon_state") == before


@pytest.mark.parametrize("which", ["network", "boot", "wallet", "no-wallet", "state"])
def test_no_reconciliation_on_mismatched_or_missing_context(calls: list[dict], which: str) -> None:
    if which == "network":
        _wallet(testnet=True)
    elif which == "boot":
        db.kv_set("daemon_state", {**_held(), "recovery_status": "checking"})
    elif which == "wallet":
        db.kv_set("daemon_state", {**_held(), "recovery_account_scope": "other-wallet"})
    elif which == "no-wallet":
        db.kv_set("forven:settings", {"hyperliquid_testnet": False})
    else:
        db.kv_set("daemon_state", ["invalid"])
    before = db.kv_get("daemon_state")
    with pytest.raises(HTTPException) as caught:
        ops._run_manual_exchange_reconcile()
    assert caught.value.status_code in (409, 503)
    assert calls == []
    assert db.kv_get("daemon_state") == before


@pytest.mark.parametrize("patch", [
    {"testnet": True}, {"synced": "true"}, {"exchange_open": None},
    {"discrepancies": None}, {"degraded": True}, {"unreachable_books": ["long"]},
    {"sqlite_open": -1}, {"error": "fake-private-key"}, {"synced": False},
])
def test_missing_or_partial_verification_preserves_a_manual_hold(
    calls: list[dict], monkeypatch: pytest.MonkeyPatch, patch: dict,
) -> None:
    monkeypatch.setattr(risk, "reconcile_all_books", lambda **kwargs: {**_complete(), **patch})
    with pytest.raises(HTTPException) as caught:
        ops._run_manual_exchange_reconcile()
    assert caught.value.status_code in (409, 502, 503)
    assert "fake-private-key" not in str(caught.value.detail)
    state = db.kv_get("daemon_state")
    assert state["recovery_requires_operator"] is True and state["recovery_active"] is True
    assert state["recovery_discrepancy_count"] == 2
    assert "fake-private-key" not in str(state)


@pytest.mark.parametrize("change", ["wallet", "newer-hold", "owner"])
def test_slow_reconciliation_cannot_overwrite_another_owner_or_a_newer_hold(
    calls: list[dict], monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    after = _held()
    def race(**kwargs: Any) -> dict:
        if change == "wallet":
            _wallet(digit="2")
        else:
            after.update({"recovery_started_at": "2026-12-01T00:00:00Z"} if change == "newer-hold" else {"pid": 10902})
            db.kv_set("daemon_state", after)
        return _complete()
    monkeypatch.setattr(risk, "reconcile_all_books", race)
    with pytest.raises(HTTPException) as caught:
        ops._run_manual_exchange_reconcile()
    assert caught.value.status_code == 409
    assert db.kv_get("daemon_state") == after


def test_cli_reconcile_verifies_the_same_network_without_adopting_or_lifting_a_hold(calls: list[dict]) -> None:
    result = CliRunner().invoke(cli, ["execution", "reconcile"])
    assert result.exit_code == 0, result.output
    assert calls == [{"testnet": False}]
    assert "MAINNET" in result.output and "Live Trades" in result.output
    assert db.kv_get("daemon_state") == _held()


def test_cli_reconcile_refuses_another_network(calls: list[dict]) -> None:
    _wallet(testnet=True)
    result = CliRunner().invoke(cli, ["execution", "reconcile"])
    assert result.exit_code == 1
    assert calls == []
    assert "Live Trades" in result.output
    assert db.kv_get("daemon_state") == _held()


def test_second_manual_pass_cannot_race_position_adoption(calls: list[dict]) -> None:
    from forven.api_domains.trading import manual_reconciliation

    with manual_reconciliation():
        with pytest.raises(HTTPException) as caught:
            ops._run_manual_exchange_reconcile()
        assert caught.value.status_code == 409
        assert calls == []
        assert db.kv_get("daemon_state") == _held()


@pytest.mark.parametrize("bad", [
    {"adopted_count": "invalid"}, {"adopted_count": True},
    {"adopted_count": 1, "adopted_positions": []}, {"adopted_positions": ["unattributed"]},
])
def test_malformed_adoption_cannot_release_recovery(
    calls: list[dict], monkeypatch: pytest.MonkeyPatch, bad: dict,
) -> None:
    monkeypatch.setattr(risk, "reconcile_all_books", lambda **kwargs: {**_complete(), **bad})
    with pytest.raises(HTTPException) as caught:
        ops._run_manual_exchange_reconcile()
    assert caught.value.status_code == 502
    assert db.kv_get("daemon_state")["recovery_active"] is True


def test_partial_adoption_retains_its_rollback_batch_and_all_gates(
    calls: list[dict], monkeypatch: pytest.MonkeyPatch,
) -> None:
    def partial(**kwargs: Any) -> dict:
        calls.append(kwargs)
        return {**_complete(), "adopted_count": 1,
                "adopted_positions": [{"trade_id": "E001", "asset": "BTC"}], "degraded": True}
    monkeypatch.setattr(risk, "reconcile_all_books", partial)
    with pytest.raises(HTTPException) as caught:
        ops._run_manual_exchange_reconcile()
    assert caught.value.status_code == 502
    state = db.kv_get("daemon_state")
    assert state["recovery_active"] is True and state["recovery_requires_operator"] is True
    assert state["recovery_batch_id"] == calls[0]["recovery_batch_id"]
    assert state["recovery_started_at"] == _held()["recovery_started_at"]


def test_unrelated_heartbeat_changes_are_merged_not_overwritten(
    calls: list[dict], monkeypatch: pytest.MonkeyPatch,
) -> None:
    def heartbeat(**kwargs: Any) -> dict:
        db.kv_set("daemon_state", {**_held(), "last_tick_ts": 42})
        return _complete()
    monkeypatch.setattr(risk, "reconcile_all_books", heartbeat)
    assert ops._run_manual_exchange_reconcile()["synced"] is True
    assert db.kv_get("daemon_state")["last_tick_ts"] == 42
