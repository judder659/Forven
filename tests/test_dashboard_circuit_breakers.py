"""Test that the dashboard response exposes circuit breaker states."""

from __future__ import annotations

from forven.circuit_breaker import State
from forven.control_plane import status as control_plane_status


def _stub_dashboard_deps(monkeypatch, *, breaker_states=None):
    """Stub the heavy dependencies of get_dashboard so it can run in tests."""
    if breaker_states is None:
        breaker_states = {"price": State.CLOSED, "trade": State.CLOSED, "account": State.CLOSED}

    monkeypatch.setattr(
        control_plane_status,
        "normalize_daemon_state",
        lambda write_back=True: {
            "running": True,
            "scan_count": 0,
            "last_prices": {},
            "account_equity": 1000.0,
            "exchange_account": {
                "accountValue": 1000.0,
                "totalMarginUsed": 0.0,
                "withdrawable": 1000.0,
                "network": "testnet",
                "source": "exchange",
                "synced_at": "2026-03-13T00:00:00+00:00",
            },
        },
    )
    monkeypatch.setattr(
        control_plane_status,
        "_extract_runtime_code_payload",
        lambda daemon: {},
    )
    monkeypatch.setattr(
        control_plane_status,
        "kv_get",
        lambda key, default=None: {
            "risk_state": {"high_water_mark": 1000.0, "drawdown_pct": 0.0},
            "daily_risk": {"current_equity": 1000.0, "start_equity": 1000.0},
            "sentiment": {},
            "simulation_state": {"active": False, "phase": "idle", "progress": 0, "prices": {}},
        }.get(key, default),
    )
    monkeypatch.setattr(control_plane_status, "get_execution_mode", lambda: "paper")
    monkeypatch.setattr(control_plane_status, "is_trading_allowed", lambda: (True, "OK"))
    monkeypatch.setattr(
        control_plane_status, "get_system_pause_state", lambda: {"paused": False},
    )
    monkeypatch.setattr(
        control_plane_status.core, "_load_settings_payload",
        lambda: {"exchange": "hyperliquid", "initial_capital": 1000.0},
    )

    # Patch the breaker module-level instances
    import forven.circuit_breaker as cb_mod
    for attr, key in [("hl_price_breaker", "price"), ("hl_trade_breaker", "trade"), ("hl_account_breaker", "account")]:
        breaker = getattr(cb_mod, attr)
        monkeypatch.setattr(breaker, "state", breaker_states[key])


def test_dashboard_includes_circuit_breakers_all_closed(forven_db, monkeypatch):
    _stub_dashboard_deps(monkeypatch)

    payload = control_plane_status.get_dashboard()

    assert "circuit_breakers" in payload
    assert payload["circuit_breakers"] == {
        "hl_price": "closed",
        "hl_trade": "closed",
        "hl_account": "closed",
    }


def test_dashboard_circuit_breakers_reflect_open_state(forven_db, monkeypatch):
    _stub_dashboard_deps(monkeypatch, breaker_states={
        "price": State.OPEN,
        "trade": State.HALF_OPEN,
        "account": State.CLOSED,
    })

    payload = control_plane_status.get_dashboard()

    assert payload["circuit_breakers"]["hl_price"] == "open"
    assert payload["circuit_breakers"]["hl_trade"] == "half_open"
    assert payload["circuit_breakers"]["hl_account"] == "closed"


def test_dashboard_circuit_breakers_all_open(forven_db, monkeypatch):
    _stub_dashboard_deps(monkeypatch, breaker_states={
        "price": State.OPEN,
        "trade": State.OPEN,
        "account": State.OPEN,
    })

    payload = control_plane_status.get_dashboard()

    assert payload["circuit_breakers"] == {
        "hl_price": "open",
        "hl_trade": "open",
        "hl_account": "open",
    }


def test_absent_signals_and_reconstructed_equity_do_not_look_verified(forven_db, monkeypatch) -> None:
    _stub_dashboard_deps(monkeypatch)
    monkeypatch.setattr(control_plane_status, "get_system_pause_state", lambda: {})
    monkeypatch.setattr(control_plane_status, "normalize_daemon_state", lambda **kwargs: {
        "exchange_account": {"source": "exchange", "network": "testnet"},
        "account_equity": 1000.0,
    })
    payload = control_plane_status.get_dashboard()
    assert payload["paused"] is None
    assert payload["risk"]["kill_switch_active"] is None
    assert payload["risk"]["daily_loss_halt"] is None
    assert payload["recovery"]["active"] is None
    assert payload["recovery"]["requires_operator"] is None
    assert payload["account"]["source"] == "estimated"
    assert payload["account"]["synced_at"] is None


def test_exchange_zero_does_not_become_simulated_starting_capital(forven_db, monkeypatch) -> None:
    _stub_dashboard_deps(monkeypatch)
    monkeypatch.setattr(control_plane_status, "normalize_daemon_state", lambda **kwargs: {
        "exchange_account": {"source": "books_only", "network": "testnet", "accountValue": 0.0},
        "account_equity": 1000.0,
    })
    account = control_plane_status.get_dashboard()["account"]
    assert account["accountValue"] == 0.0
    assert account["source"] == "books_only"


def test_slow_dashboard_read_cannot_revert_recovery_or_erase_book_state(forven_db, monkeypatch):
    from forven import daemon, db

    _stub_dashboard_deps(monkeypatch)
    latest = {"recovery_active": True, "exchange_account": {"books": {"long": 100}}}

    def respond(**kwargs):
        db.kv_set("daemon_state", latest)
        return {"source": "books_only", "accountValue": 100, "books": {"long": 100}}

    monkeypatch.setattr("forven.api_domains.trading._resolve_exchange_testnet", lambda: True)
    monkeypatch.setattr(daemon, "_book_aware_account_value", respond)
    payload = control_plane_status.get_dashboard(require_account_connection=True)
    assert db.kv_get("daemon_state") == latest
    assert payload["account"]["network"] == "testnet"
    assert payload["account"]["withdrawable"] is None
    assert payload["account"]["totalMarginUsed"] is None


def test_network_of_recovery_is_not_proof_of_account_network(forven_db, monkeypatch):
    _stub_dashboard_deps(monkeypatch)
    monkeypatch.setattr(control_plane_status, "normalize_daemon_state", lambda **kwargs: {
        "recovery_network": "mainnet",
        "exchange_account": {"source": "exchange", "accountValue": 123, "synced_at": "2026-12-13"},
    })
    payload = control_plane_status.get_dashboard()
    assert payload["recovery"]["network"] == "mainnet"
    assert payload["account"]["network"] is None


def test_strict_dashboard_does_not_expose_provider_error(forven_db, monkeypatch):
    import pytest

    from forven import daemon

    _stub_dashboard_deps(monkeypatch)
    monkeypatch.setattr("forven.api_domains.trading._resolve_exchange_testnet", lambda: True)

    def unavailable(**kwargs):
        raise RuntimeError("sensitive upstream details")

    monkeypatch.setattr(daemon, "_book_aware_account_value", unavailable)
    with pytest.raises(control_plane_status.HTTPException) as exc:
        control_plane_status.get_dashboard(require_account_connection=True)
    assert exc.value.status_code == 503
    assert "sensitive" not in exc.value.detail


def test_cached_book_read_is_not_fresh_capital_and_recovers(forven_db, monkeypatch) -> None:
    from forven import daemon
    from forven.api_domains.paper import _resolve_real_account_snapshot

    _stub_dashboard_deps(monkeypatch)
    state = {}
    monkeypatch.setattr(control_plane_status, "normalize_daemon_state", lambda **kwargs: state)
    for degraded in (False, True, False):
        daemon._persist_exchange_account_snapshot(state, {
            "source": "books_only", "accountValue": 400, "books": {"long": 400}, "degraded": degraded,
        }, testnet=True)
        payload = control_plane_status.get_dashboard()
        account = payload["account"]
        assert account["network"] == "testnet"
        assert account["degraded"] is degraded
        assert account["source"] == ("estimated" if degraded else "books_only")
        assert (account["synced_at"] is None) is degraded
        assert _resolve_real_account_snapshot(state)["available"] is (not degraded)
        if degraded:
            assert account["withdrawable"] is None
            assert account["totalMarginUsed"] is None


def test_strict_dashboard_refuses_cached_book_equity(forven_db, monkeypatch) -> None:
    import pytest

    from forven import daemon

    _stub_dashboard_deps(monkeypatch)
    monkeypatch.setattr("forven.api_domains.trading._resolve_exchange_testnet", lambda: True)
    monkeypatch.setattr(daemon, "_book_aware_account_value", lambda **kwargs: {
        "source": "books_only", "accountValue": 400, "degraded": True,
    })
    with pytest.raises(control_plane_status.HTTPException) as exc:
        control_plane_status.get_dashboard(require_account_connection=True)
    assert exc.value.status_code == 503


def test_same_network_wallet_change_invalidates_existing_snapshot(forven_db, monkeypatch) -> None:
    from forven import daemon
    from forven.api_domains.paper import _resolve_real_account_snapshot

    _stub_dashboard_deps(monkeypatch)
    state = {}
    stamp = ["a" * 64]
    monkeypatch.setattr(daemon, "account_scope", lambda testnet: stamp[0])
    monkeypatch.setattr("forven.api_domains.trading._resolve_exchange_testnet", lambda: True)
    monkeypatch.setattr(control_plane_status, "normalize_daemon_state", lambda **kw: state)
    daemon._persist_exchange_account_snapshot(state, {
        "accountValue": 500, "withdrawable": 470, "source": "exchange", "account_scope": stamp[0],
    }, testnet=True)
    assert control_plane_status.get_dashboard()["account"]["account_scope"] == stamp[0]
    assert _resolve_real_account_snapshot(state)["available"]
    stamp[0] = "b" * 64
    account = control_plane_status.get_dashboard()["account"]
    assert account["degraded"] and not account.get("account_scope")
    assert account["withdrawable"] is None and account["synced_at"] is None
    assert account["accountValue"] is None and account["network"] is None
    assert not _resolve_real_account_snapshot(state)["available"]
