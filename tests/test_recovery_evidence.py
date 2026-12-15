"""Only complete, same-network reconciliation can release an operator hold."""

from typing import Any

import pytest

from forven import daemon
from forven.db import kv_get, kv_set


def _held() -> dict[str, Any]:
    return {
        "recovery_active": True,
        "recovery_status": "blocked",
        "recovery_requires_operator": True,
        "recovery_network": "testnet",
        "recovery_discrepancy_count": 2,
        "recovery_summary": "Check credentials and outstanding positions.",
        "last_reconcile_error": "No verified private key.",
    }


@pytest.fixture
def exchange_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(daemon, "get_execution_mode", lambda: "paper")
    monkeypatch.setattr(daemon, "_get_testnet", lambda: True)
    monkeypatch.setattr(daemon, "_exchange_credentials_status", lambda: (True, None))
    monkeypatch.setattr(daemon, "get_positions", lambda **_: {"positions": []})
    monkeypatch.setattr(daemon, "get_open_orders", lambda **_: [])
    monkeypatch.setattr(daemon, "get_account_value", lambda **_: None)
    monkeypatch.setattr(daemon, "sync_from_trades", lambda: None)
    monkeypatch.setattr(daemon, "_count_sub_account_holdings", lambda _: (0, 0))


def test_credential_edits_cannot_clear_reconciliation(forven_db: object, monkeypatch: pytest.MonkeyPatch) -> None:
    from forven.api_core import put_settings_section

    monkeypatch.setattr("forven.exchange.hyperliquid._get_creds", lambda: {})
    kv_set("daemon_state", _held())
    saved = put_settings_section("hyperliquid", {"api_secret_key": "0x" + "2" * 64, "use_testnet": True})
    assert saved["hyperliquid_has_key"] is True
    assert kv_get("daemon_state") == _held()


def test_missing_credentials_do_not_erase_a_persisted_hold(
    exchange_reads: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(daemon, "_exchange_credentials_status", lambda: (False, "No credentials"))
    recovery = daemon.run_startup_recovery_preflight(_held())
    assert recovery["recovery_active"] is True
    assert recovery["recovery_requires_operator"] is True
    assert recovery["recovery_discrepancy_count"] == 2


@pytest.mark.parametrize("status", ["exchange_unreachable", "error_transient", "checking"])
def test_boot_fallback_preserves_a_hold_during_a_transient_error(forven_db: object, status: str) -> None:
    state = {**_held(), "recovery_status": status, "recovery_discrepancy_count": 0}
    kv_set("daemon_state", state)
    daemon.mark_boot_recovery_pending()
    daemon.clear_boot_recovery_pending()
    assert kv_get("daemon_state") == state


@pytest.mark.parametrize("recon", [
    {}, {"synced": True}, {"synced": False, "discrepancies": []}, {"synced": "false", "discrepancies": []},
    {"synced": True, "discrepancies": [], "degraded": True, "unreachable_books": ["short"]},
    {"synced": True, "discrepancies": [], "testnet": False},
    {"synced": True, "discrepancies": [], "unreachable_books": ["master"]},
    {"synced": True, "discrepancies": None}, {"synced": True, "discrepancies": [], "exchange_open": -1},
    {"synced": True, "discrepancies": [], "exchange_open": "invalid"},
])
@pytest.mark.parametrize("startup", [True, False])
def test_only_affirmative_reconciliation_can_release_a_hold(
    exchange_reads: None, monkeypatch: pytest.MonkeyPatch, recon: dict[str, Any], startup: bool,
) -> None:
    state = _held()
    if startup:
        monkeypatch.setattr(daemon, "reconcile_all_books", lambda **_: recon)
        daemon.run_startup_recovery_preflight(state)
    else:
        daemon._update_recovery_state_from_reconcile(state, recon, source="periodic")
    assert state["recovery_active"] is True
    assert state["recovery_requires_operator"] is True
    assert state["recovery_discrepancy_count"] >= 2
    assert state["recovery_status"] not in {"resolved", "ok"}
    daemon._update_recovery_state_from_reconcile(
        state, {"synced": True, "testnet": True, "discrepancies": [], "exchange_open": 0}, source="periodic"
    )
    assert state["recovery_active"] is False
    assert state["recovery_status"] == "resolved"


def test_sustained_partial_read_escalates_like_a_full_outage(
    exchange_reads: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(daemon, "_seconds_since", lambda _: daemon._RECONCILE_OUTAGE_ESCALATE_SECONDS + 1)
    state: dict[str, Any] = {"recovery_first_unreachable_at": "2026-01-01T00:00:00Z"}
    daemon._update_recovery_state_from_reconcile(
        state, {"degraded": True, "discrepancies": [], "unreachable_books": ["long"]}, source="periodic"
    )
    assert state["recovery_active"] is True
    assert state["recovery_requires_operator"] is True
    assert "long" in state["recovery_summary"]


def test_real_discrepancy_takes_priority_over_an_unavailable_book(exchange_reads: None) -> None:
    state: dict[str, Any] = {}
    daemon._update_recovery_state_from_reconcile(
        state, {
            "error": "Partial read", "error_kind": "fetch_unavailable", "degraded": True,
            "discrepancies": [{"type": "missing_in_sqlite"}], "exchange_open": 1,
        },
        source="periodic",
    )
    assert state["recovery_active"] and state["recovery_requires_operator"]
    assert state["recovery_discrepancy_count"] == 1


def test_network_switch_cannot_resolve_a_hold_on_another_network(
    exchange_reads: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(daemon, "_get_testnet", lambda: False)
    monkeypatch.setattr(daemon, "reconcile_all_books", lambda **_: pytest.fail("wrong exchange network"))
    state = _held()
    daemon.run_startup_recovery_preflight(state)
    assert state["recovery_active"] and state["recovery_network"] == "testnet"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["missing credentials", "partial", "changed in flight", "held other network", "aligned"])
async def test_periodic_status_matches_reconciliation_evidence(
    exchange_reads: None, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    state = _held()
    selected = {"testnet": case != "held other network"}
    monkeypatch.setattr(daemon, "_get_testnet", lambda: selected["testnet"])
    monkeypatch.setattr(daemon, "_exchange_credentials_status", lambda: (case != "missing credentials", "Missing credentials"))
    monkeypatch.setattr(daemon, "_persist_daemon_state", lambda state: state)

    async def read(name: str, *_args: object, **_kwargs: object) -> dict:
        if name != "daemon.reconcile_all_books":
            return {}
        assert case not in {"missing credentials", "held other network"}
        if case == "changed in flight":
            selected["testnet"] = False
        return {"testnet": True, "synced": True, "discrepancies": [], "exchange_open": 0, "degraded": case == "partial"}

    monkeypatch.setattr(daemon, "_to_thread_with_timeout", read)
    await daemon._run_tick(state, {"BTC": 100.0}, "ws", [0.0])
    assert state["recovery_active"] is (case != "aligned")
    assert state["recovery_requires_operator"] is (case != "aligned")
    assert state["last_reconcile_status"] == ("ok" if case == "aligned" else "error")
    assert state["recovery_network"] == "testnet"
