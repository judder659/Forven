"""The daemon and operator can publish recovery evidence between one another's ticks."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from forven import daemon, db
from forven.control_plane import ops
from forven.control_plane.manual_reconcile import ReconcileScope


@pytest.fixture
def owner(forven_db: object, monkeypatch: pytest.MonkeyPatch) -> dict:
    monkeypatch.setattr(daemon, "_get_testnet", lambda: True)
    monkeypatch.setattr(daemon, "_exchange_credentials_status", lambda: (True, None))
    state = {
        **daemon._default_recovery_state(),
        "pid": 3999981, "running": True, "start_ts": 100.0, "tick_count": 1,
        "recovery_network": "testnet", "recovery_status": "aligned",
    }
    db.kv_set("daemon_state", state)
    return state


def _manual(*, aligned: bool = False) -> dict:
    wallet = SimpleNamespace(testnet=True, scope="scope-a", is_current=lambda: True)
    stored = db.kv_get("daemon_state")
    scope = ReconcileScope.capture(wallet, stored, held=daemon._recovery_hold(stored))
    return ops._update_daemon_recovery_from_reconcile(
        {
            "testnet": True, "synced": aligned, "exchange_open": 2,
            "discrepancies": [] if aligned else [{"type": "missing_in_sqlite", "details": "open exposure"}],
            "adopted_count": 0 if aligned else 1,
        },
        scope=scope, source="manual", recovery_batch_id="batch-a",
    )


def _evidence(state: dict) -> dict:
    return {
        key: value for key, value in state.items()
        if key.startswith(("recovery_", "last_reconcile")) or key == "reconciliation_issues"
    }


@pytest.mark.parametrize("action", ["manual hold", "manual clear", "rollback"])
def test_late_market_tick_preserves_operator_recovery_and_fresh_prices(owner: dict, action: str) -> None:
    held = _manual()
    assert held["recovery_requires_operator"]
    if action == "manual clear":
        owner.update(held)
        expected = _manual(aligned=True)
        assert not expected["recovery_active"]
    elif action == "rollback":
        expected = ops._mark_recovery_batch_rolled_back("batch-a", {"rolled_back_count": 1})
        assert expected["recovery_status"] == "rolled_back"
    else:
        expected = held
    owner.update(tick_count=2, last_tick_ts=123.0, last_prices={"BTC": 99.0})
    daemon._persist_daemon_state(owner)
    saved = db.kv_get("daemon_state")
    assert _evidence(saved) == _evidence(expected)
    assert _evidence(owner) == _evidence(expected)
    assert saved["tick_count"] == 2 and saved["last_prices"] == {"BTC": 99.0}
    assert saved["last_tick_ts"] == 123.0
    details = db.kv_get("ops_manual_action_state")["exchange_recovery"]["details"]
    assert details["requires_operator"] is expected["recovery_requires_operator"]
    assert details["batch_id"] == expected["recovery_batch_id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("candle_refresh", [False, True])
async def test_newer_manual_hold_beats_an_already_started_periodic_read(
    owner: dict, monkeypatch: pytest.MonkeyPatch, candle_refresh: bool,
) -> None:
    manual = {}

    async def read(name: str, *_args: object, **_kwargs: object) -> dict:
        if name != "daemon.reconcile_all_books":
            return {}
        manual.update(_manual())
        if candle_refresh:
            owner["last_candle_sync"] = "recent"
            daemon._persist_daemon_state(owner)
        return {"testnet": True, "synced": True, "discrepancies": [], "exchange_open": 0}

    monkeypatch.setattr(daemon, "_to_thread_with_timeout", read)
    await daemon._run_tick(owner, {"BTC": 123.0}, "ws", [0.0])
    assert manual["recovery_requires_operator"] and manual["recovery_discrepancy_count"] == 1
    saved = db.kv_get("daemon_state")
    assert _evidence(saved) == _evidence(manual)
    assert _evidence(owner) == _evidence(manual)
    assert saved["last_prices"] == {"BTC": 123.0}


@pytest.mark.parametrize("handoff", ["replacement", "shutdown"])
def test_late_write_cannot_resurrect_an_outgoing_daemon(owner: dict, handoff: str) -> None:
    held = _manual()
    if handoff == "replacement":
        successor = {"pid": owner["pid"] + 1, "start_ts": owner["start_ts"] + 1, "running": True}
        assert daemon._begin_owner_recovery(successor)
        saved = db.kv_get("daemon_state")
        assert saved["recovery_account_scope"] == held["recovery_account_scope"]
        assert saved["recovery_status"] == "checking"
    else:
        saved = {**held, "running": False}
        db.kv_set("daemon_state", saved)
    owner.update(tick_count=5)
    daemon._persist_daemon_state(owner)
    assert db.kv_get("daemon_state") == saved


def test_failed_heartbeat_does_not_announce_a_false_clear(
    owner: dict, caplog: pytest.LogCaptureFixture,
) -> None:
    held = _manual()
    action = db.kv_get("ops_manual_action_state")
    with db.get_db_immediate():
        daemon._persist_daemon_state(owner)
    assert "lock contention" in caplog.text
    assert db.kv_get("daemon_state") == held
    assert db.kv_get("ops_manual_action_state") == action
    owner.update(tick_count=7)
    daemon._persist_daemon_state(owner)
    assert db.kv_get("daemon_state")["tick_count"] == 7
    assert _evidence(owner) == _evidence(held)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["same", "changed", "unreadable", "changed during read"])
async def test_periodic_release_requires_the_original_wallet(
    owner: dict, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    held = _manual()
    daemon._persist_daemon_state(owner)
    assert owner["recovery_account_scope"] == held["recovery_account_scope"]
    selected = {"changed": "scope-b", "unreadable": None}.get(change, "scope-a")
    monkeypatch.setattr(daemon, "account_scope", lambda testnet: selected)
    checks = []

    async def read(name: str, *_args: object, **_kwargs: object) -> dict:
        nonlocal selected
        if name != "daemon.reconcile_all_books":
            return {}
        checks.append(selected)
        if change == "changed during read":
            selected = "scope-b"
        return {"testnet": True, "synced": True, "discrepancies": [], "exchange_open": 0}

    monkeypatch.setattr(daemon, "_to_thread_with_timeout", read)
    await daemon._run_tick(owner, {"BTC": 222.0}, "ws", [0.0])
    saved = db.kv_get("daemon_state")
    assert saved["last_prices"] == {"BTC": 222.0}
    assert saved["recovery_requires_operator"] is (change != "same")
    assert saved["recovery_active"] is (change != "same")
    if change == "same":
        assert not saved.get("recovery_account_scope")
        assert saved["last_reconcile_status"] == "ok"
    else:
        assert saved["recovery_account_scope"] == "scope-a"
        assert saved["last_reconcile_status"] == "error"
    assert checks == (["scope-a"] if change in {"same", "changed during read"} else [])


@pytest.mark.parametrize("change", ["changed", "changed during read"])
def test_startup_never_adopts_or_clears_a_hold_on_a_different_wallet(
    owner: dict, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    _manual()
    successor = {"pid": owner["pid"] + 1, "start_ts": owner["start_ts"] + 1, "running": True}
    assert daemon._begin_owner_recovery(successor)
    selected = "scope-b" if change == "changed" else "scope-a"
    monkeypatch.setattr(daemon, "account_scope", lambda testnet: selected)
    monkeypatch.setattr(daemon, "get_execution_mode", lambda: "paper")
    monkeypatch.setattr(daemon, "get_positions", lambda **_: {"positions": []})
    monkeypatch.setattr(daemon, "get_open_orders", lambda **_: [])
    monkeypatch.setattr(daemon, "get_account_value", lambda **_: None)
    monkeypatch.setattr(daemon, "sync_from_trades", lambda: None)
    monkeypatch.setattr(daemon, "_count_sub_account_holdings", lambda _: (0, 0))
    checks = []

    def reconcile(**kwargs: object) -> dict:
        nonlocal selected
        checks.append(selected)
        selected = "scope-b"
        return {"testnet": True, "synced": True, "discrepancies": [], "exchange_open": 0}

    monkeypatch.setattr(daemon, "reconcile_all_books", reconcile)
    daemon.run_startup_recovery_preflight(successor)
    daemon._persist_daemon_state(successor)
    saved = db.kv_get("daemon_state")
    assert saved["recovery_requires_operator"] and saved["recovery_active"]
    assert saved["recovery_account_scope"] == "scope-a"
    assert checks == (["scope-a"] if change == "changed during read" else [])


def test_shutdown_cannot_revive_an_operator_resolved_hold(
    owner: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner.update(_manual())
    resolved = _manual(aligned=True)
    monkeypatch.setattr(daemon, "_release_daemon_lock", lambda: None)
    daemon._daemon_shutdown_bookkeeping(owner)
    saved = db.kv_get("daemon_state")
    assert not saved["running"] and saved["recovery_active"]
    assert saved["recovery_status"] == "checking"
    assert not saved["recovery_requires_operator"]
    assert saved["last_reconcile"] == resolved["last_reconcile"]
    assert not saved.get("recovery_account_scope")


def test_recovery_and_its_operator_summary_are_visible_together(
    owner: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    daemon._persist_daemon_state(owner)
    publish = daemon.publish_recovery_operator_state
    observations = []

    def observe(*args: object, **kwargs: object) -> dict:
        # A second SQLite connection reads committed values only. It must
        # never see an open admission gate next to an operator-required hold.
        with db.get_db() as conn:
            view = {
                row["key"]: json.loads(row["value"]) for row in conn.execute(
                    "SELECT * FROM kv WHERE key IN ('daemon_state', 'ops_manual_action_state')"
                )
            }
        details = view["ops_manual_action_state"]["exchange_recovery"]["details"]
        observations.append((view["daemon_state"]["recovery_active"], details["active"]))
        return publish(*args, **kwargs)

    monkeypatch.setattr(daemon, "publish_recovery_operator_state", observe)
    _manual()
    _manual(aligned=True)
    assert observations == [(False, False), (True, True)]
    assert not db.kv_get("daemon_state")["recovery_active"]
    assert not db.kv_get("ops_manual_action_state")["exchange_recovery"]["details"]["active"]


def test_operator_summary_failure_cannot_roll_back_the_admission_hold(
    owner: dict, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    def unavailable(*args: object, **kwargs: object) -> None:
        raise RuntimeError("status unavailable")

    monkeypatch.setattr(daemon, "publish_recovery_operator_state", unavailable)
    _manual()
    assert db.kv_get("daemon_state")["recovery_requires_operator"]
    assert "recovery summary" in caplog.text.lower()


@pytest.mark.asyncio
async def test_periodic_read_started_after_manual_clear_can_raise_a_new_hold(
    owner: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No intervening candle update has copied the recent manual decision into
    # the daemon's local dictionary. A new divergence must still stop entries.
    owner.update(_manual())
    _manual(aligned=True)
    monkeypatch.setattr(daemon, "account_scope", lambda testnet: "scope-a")

    async def read(name: str, *_args: object, **_kwargs: object) -> dict:
        if name != "daemon.reconcile_all_books":
            return {}
        return {
            "testnet": True, "synced": False, "exchange_open": 2,
            "discrepancies": [{"type": "missing_in_sqlite", "details": "new exposure"}],
        }

    monkeypatch.setattr(daemon, "_to_thread_with_timeout", read)
    await daemon._run_tick(owner, {"BTC": 223.0}, "ws", [0.0])
    saved = db.kv_get("daemon_state")
    assert saved["recovery_active"] and saved["recovery_requires_operator"]
    assert saved["recovery_discrepancy_count"] == 1
    assert saved["last_reconcile_status"] == "issues"
    assert saved["last_prices"] == {"BTC": 223.0}


@pytest.mark.asyncio
async def test_outgoing_daemon_skips_scheduled_reconciliation_after_handoff(
    owner: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    successor = {"pid": owner["pid"] + 1, "start_ts": owner["start_ts"] + 1, "running": True}
    daemon._begin_owner_recovery(successor)

    async def read(name: str, *_args: object, **_kwargs: object) -> dict:
        assert name != "daemon.reconcile_all_books", "outgoing owner must not reconcile"
        return {}

    monkeypatch.setattr(daemon, "_to_thread_with_timeout", read)
    last_attempt = [0.0]
    await daemon._run_tick(owner, {"BTC": 223.0}, "ws", last_attempt)
    assert db.kv_get("daemon_state") == successor
    assert last_attempt == [0.0]


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["partial", "changed", "network", "error"])
async def test_periodic_alignment_cannot_be_renewed_by_an_incomplete_read(
    owner: dict,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
) -> None:
    identity = ["first"]
    monkeypatch.setattr(daemon, "_get_testnet", lambda: False)
    monkeypatch.setattr(daemon, "account_scope", lambda testnet: identity[0])
    clean = {"synced": True, "discrepancies": [], "exchange_open": 0, "testnet": False}
    response = clean.copy()

    async def read(name: str, *_args: object, **_kwargs: object) -> dict:
        if name != "daemon.reconcile_all_books":
            return {}
        if fault == "changed" and response.get("second"):
            identity[0] = "switched"
        return response

    monkeypatch.setattr(daemon, "_to_thread_with_timeout", read)
    await daemon._run_tick(owner, {"BTC": 100.0}, "ws", [0.0])
    assert db.kv_get("daemon_state")["last_reconcile_scope"] == "first"

    response["second"] = True
    response.update(
        {
            "partial": {"unreachable_books": ["short"]},
            "changed": {},
            "network": {"testnet": True},
            "error": {"error": "read failed"},
        }[fault]
    )
    await daemon._run_tick(owner, {"BTC": 101.0}, "ws", [0.0])
    saved = db.kv_get("daemon_state")
    assert not saved.get("last_reconcile_scope")
    assert saved["last_reconcile_status"] == "error"
