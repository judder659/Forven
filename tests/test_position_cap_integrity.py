"""Position limits must survive another writer, bad storage and failed cleanup."""

import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import pytest
from eth_account import Account
from hyperliquid.utils.signing import order_request_to_order_wire, order_wires_to_order_action, sign_l1_action

from forven import db
from forven.exchange import hyperliquid as hl
from forven.exchange import risk
from tests.test_engine_audit_phase1 import _patch_hl

KEY = "forven:live:asset_ceilings"


def _raw(value: str) -> None:
    with db.get_db() as conn:
        conn.execute("INSERT OR REPLACE INTO kv(key, value, updated_at) VALUES (?, ?, 'test')", (KEY, value))


def _stored() -> str:
    with db.get_db() as conn:
        return conn.execute("SELECT value FROM kv WHERE key = ?", (KEY,)).fetchone()[0]


def test_simultaneous_position_cap_updates_keep_every_strategy_and_bot(forven_db: Path) -> None:
    risk.set_live_notional_ceiling("old", 30)
    risk.set_live_notional_ceiling("bot:existing", 9)
    changes = {"old": None, **{f"S{i}": 10 + i for i in range(10)}, "bot:new": 55}
    ready = threading.Barrier(len(changes))

    def write(sid: str) -> None:
        ready.wait(timeout=10)
        risk.set_live_notional_ceiling(sid, changes[sid], actor="test")

    with ThreadPoolExecutor(max_workers=len(changes)) as pool:
        list(pool.map(write, changes))
    limits = {sid: row["ceiling_usd"] for sid, row in json.loads(_stored()).items()}
    assert limits == {"bot:existing": 9, **{s: n for s, n in changes.items() if n is not None}}


@pytest.mark.parametrize("raw", ["{broken", "[]", "null", "true"])
def test_unreadable_caps_block_opens_and_cannot_be_overwritten(forven_db: Path, raw: str) -> None:
    _raw(raw)
    ok, detail = risk.check_live_strategy_ceiling("S1", 200)
    assert not ok and "ceiling" in detail
    with pytest.raises(ValueError, match="ceiling"):
        risk.set_live_notional_ceiling("S2", 12)
    assert _stored() == raw
    report = risk.live_portfolio_budget_snapshot(equity=2000)
    assert "ceiling" in report["ceiling_error"]
    assert not report["strategy_sizing"]


@pytest.mark.parametrize("cap", [None, {}, 0, -5, False, True, float("inf"), float("nan"), "bad"])
def test_a_broken_record_is_not_an_explicit_removal(forven_db: Path, cap: object) -> None:
    db.kv_set(KEY, {"S1": {"ceiling_usd": cap}})
    assert not risk.check_live_strategy_ceiling("S1", 0.1)[0]
    # A deliberate repair must remain possible without deleting the database.
    risk.set_live_notional_ceiling("S1", 34.17)
    assert risk.check_live_strategy_ceiling("S1", 34.17)[0]
    assert not risk.check_live_strategy_ceiling("S1", 34.18)[0]


@pytest.mark.parametrize("cap", [True, 0.001, 4.127, float("inf"), float("nan")])
def test_direct_arm_and_set_cannot_round_away_a_limit(forven_db: Path, cap: object) -> None:
    risk.set_live_notional_ceiling("S1", 12)
    assert risk.validate_go_live_confirmation("GO LIVE", cap)
    with pytest.raises(ValueError):
        risk.set_live_notional_ceiling("S1", cap)
    assert risk.get_live_notional_ceilings()["S1"]["ceiling_usd"] == 12


def test_failed_strategy_lookup_does_not_revoke_active_caps(forven_db: Path) -> None:
    risk.set_live_notional_ceiling("live", 10)
    with db.get_db() as conn:
        conn.execute("INSERT INTO strategies (id, name, stage) VALUES ('live', 'Test', 'live_graduated')")
        conn.execute("ALTER TABLE strategies RENAME TO strategies_during_migration")
    assert risk.revoke_dead_strategy_ceilings() == []
    assert not risk.check_live_strategy_ceiling("live", 11)[0]


def test_unavailable_limits_are_visible_only_on_live_sessions(forven_db: Path) -> None:
    from forven.api_domains.paper import _collect_compat_paper_sessions
    from forven.bot_factory.live_exec import live_ceiling

    with db.get_db() as conn:
        conn.executemany(
            "INSERT INTO strategies (id, name, stage) VALUES (?, ?, ?)",
            [("S1", "Live", "live_graduated"), ("S2", "Paper", "paper")],
        )
    _raw("{corrupt")
    sessions = {r["strategy_id"]: r for r in _collect_compat_paper_sessions(include_deployed=True)}
    assert sessions["S2"]["ceiling_error"] is None
    assert "blocked" in sessions["S1"]["ceiling_error"]
    assert live_ceiling("b1") is None


def test_api_reports_corrupt_caps_without_exposing_saved_data(forven_db: Path) -> None:
    from fastapi.testclient import TestClient

    from forven.api import app

    with db.get_db() as conn:
        conn.execute("INSERT INTO strategies (id, name, stage) VALUES ('S1','Live','live_graduated')")
    invalid = "{private-marker"
    _raw(invalid)
    client = TestClient(app, raise_server_exceptions=False)
    try:
        url = "/api/strategies/S1/live-ceiling"
        precision = client.put(url, json={"ceiling_usd": 12.999})
        assert precision.status_code == 422 and "decimal" in precision.text
        unavailable = client.put(url, json={"ceiling_usd": 120.90})
        assert unavailable.status_code == 503 and "ceiling" in unavailable.text
        assert "private-marker" not in unavailable.text
        assert _stored() == invalid
    finally:
        client.close()


@pytest.mark.parametrize("value", [False, -0.1, 0.0, float("nan"), float("inf")])
def test_bad_notional_never_reaches_live_admission(forven_db: Path, value: object) -> None:
    risk.set_live_notional_ceiling("S1", 25)
    assert risk.check_live_strategy_ceiling("S1", value)[0] is False


def test_audit_and_cap_commit_together(forven_db: Path) -> None:
    risk.set_live_notional_ceiling("S1", 15)
    with db.get_db() as conn:
        conn.execute("""CREATE TRIGGER reject_cap_log BEFORE INSERT ON activity_log
            WHEN new.source = 'risk' BEGIN SELECT RAISE(ABORT, 'audit unavailable'); END""")
    with pytest.raises((ValueError, sqlite3.IntegrityError)):
        risk.set_live_notional_ceiling("S1", 60)
    assert not risk.check_live_strategy_ceiling("S1", 25)[0]


def test_cap_admission_preserves_venue_bracket_and_signed_action(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The transport is inert. The real adapter emits the request and the SDK
    # signs the resulting order wires offline with a disposable key.
    wallet = Account.create()
    vault = "0x" + "12" * 20
    exchange = Mock()
    exchange.bulk_orders.return_value = {"status": "ok", "response": {"data": {"statuses": [
        {"filled": {"oid": 10, "avgPx": "100", "totalSz": "1"}},
        {"resting": {"oid": 11}}, {"resting": {"oid": 12}},
    ]}}}
    _patch_hl(monkeypatch, hl, exchange)
    route = Mock(return_value=(exchange, object(), wallet.address))
    monkeypatch.setattr(hl, "_exchange_for_trading", route)

    def attempt() -> tuple | None:
        if not risk.check_live_strategy_ceiling("S1", 100)[0]:
            return None
        receipt = hl.market_order(
            "BTC", "buy", 1, stop_loss_price=95, take_profit_price=110,
            idempotency_key="cap-parity", testnet=True, vault_address=vault,
        )
        assert route.call_args.args == (True,) and route.call_args.kwargs == {"vault_address": vault}
        requests = exchange.bulk_orders.call_args.args[0]
        assert [order["reduce_only"] for order in requests] == [False, True, True]
        assert [order["is_buy"] for order in requests] == [True, False, False]
        action = order_wires_to_order_action([order_request_to_order_wire(order, 0) for order in requests])
        return receipt, action, sign_l1_action(wallet, action, vault, 1700000000000, None, False)

    reference = attempt()
    assert reference is not None
    risk.set_live_notional_ceiling("S1", 100)
    assert attempt() == reference
    risk.set_live_notional_ceiling("S1", 99.99)
    assert attempt() is None
    _raw("{")
    assert attempt() is None
    assert route.call_count == exchange.bulk_orders.call_count == 2
