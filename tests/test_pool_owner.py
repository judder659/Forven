"""Revision 8 owner isolation and the adapter's effect surface."""

import ast
import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from forven.portfolio import ownership as own
from forven.portfolio.ledger import Conflict
from forven.portfolio.schema import install

ROOT = Path(__file__).parents[1]


def test_only_reviewed_effects_can_acquire_a_venue() -> None:
    tree = ast.parse((ROOT / "forven/exchange/hyperliquid.py").read_text())
    writers = {
        fn.name
        for fn in tree.body
        if isinstance(fn, ast.FunctionDef)
        if any(
            isinstance(n, ast.Call)
            and isinstance(n.func, ast.Name)
            and n.func.id == "_exchange_for_trading"
            for n in ast.walk(fn)
        )
    }
    assert writers == {
        "market_order",
        "limit_order",
        "cancel_order",
        "set_leverage",
        "place_protective_stop",
        "place_take_profit",
        "cancel_all_orders",
        "close_position",
    }
    definitions = {fn.name: fn for fn in tree.body if isinstance(fn, ast.FunctionDef)}

    def calls(fn: ast.AST, name: str) -> list[ast.Call]:
        return [n for n in ast.walk(fn) if isinstance(n, ast.Call)
                and isinstance(n.func, ast.Name) and n.func.id == name]

    # A delegated effect must consume the exact route and client acquired
    # by close_position. New writers and unrelated submitters still fail.
    submitters = {name for name, fn in definitions.items() if calls(fn, "_submit")}
    assert submitters - writers == {"_try_maker_close"}
    owner, helper = definitions["close_position"], definitions["_try_maker_close"]
    acquisition, = calls(owner, "_exchange_for_trading")
    delegated, = calls(tree, helper.name)
    assert delegated in calls(owner, helper.name) and acquisition.lineno < delegated.lineno
    assignment, = [n for n in ast.walk(owner) if isinstance(n, ast.Assign) and n.value is acquisition]
    assert ast.unparse(assignment.targets[0]) == "(exchange, info, address)"
    names = ["exchange", "info", "asset", "is_buy", "size", "testnet", "address"]
    assert [ast.unparse(arg) for arg in delegated.args] == [arg.arg for arg in helper.args.args] == names
    assert {kw.arg: ast.unparse(kw.value) for kw in delegated.keywords} == {
        "trade_id": "maker_trade_id", "claim": "claim",
    }
    for target in ("exchange", "info", "address"):
        stores = [node for node in ast.walk(owner) if isinstance(node, ast.Name)
                  and node.id == target and isinstance(node.ctx, ast.Store)]
        assert len(stores) == 1 and stores[0].lineno == acquisition.lineno
        assert not any(isinstance(node, ast.Name) and node.id == target and isinstance(node.ctx, ast.Store)
                       for node in ast.walk(helper))
    order, cancel = sorted(calls(helper, "_submit"), key=lambda n: n.lineno)
    assert ast.unparse(order.args[2]) == "exchange.order"
    assert [kw.arg for kw in order.keywords] == ["reduce_only", "cloid", "_retry_check"]
    assert ast.literal_eval(order.keywords[0].value) is True
    assert ast.unparse(cancel.args[2]) == "exchange.cancel"
    for call in (order, cancel):
        assert [ast.unparse(k.value) for k in call.keywords if k.arg == "_retry_check"] == [
            "lambda: _check_close_claim(trade_id, claim)"
        ]
    assert len(cancel.keywords) == 1


def test_fail_closed_owner_and_allocator() -> None:
    conn = sqlite3.connect(":memory:")
    install(conn)
    assert own.allocator() == "slots"
    for mode in ("slots", "compare"):
        own.require_incumbent(mode)
    for mode in ("pool", "typo", "", None):
        with pytest.raises(Conflict):
            own.require_incumbent(mode)
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        for network in ("mainnet", "testnet"):
            with pytest.raises(Conflict, match="external_signer_required"):
                own.provision(
                    conn, own.Account(network=network, owner="fake"), "v1", 10, 100
                )
        for action in ("open", "exit", "protect", "cancel", "leverage", "flatten"):
            with pytest.raises(Conflict, match="owner_missing"):
                own.authorize(conn, own.Writer("missing", 2, "old"), 21, effect=action)


def test_atomic_install_and_recovery(tmp_path: Path) -> None:
    path = tmp_path / "orders.db"
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("CREATE TABLE legacy(id TEXT PRIMARY KEY)")
    conn.execute("INSERT INTO legacy VALUES('keep')")
    conn.commit()
    conn.execute("BEGIN")
    install(conn)
    conn.rollback()
    assert (
        conn.execute("SELECT 1 FROM sqlite_master WHERE name='pool_orders'").fetchone()
        is None
    )
    install(conn)
    install(conn)
    assert conn.execute("SELECT id FROM legacy").fetchall() == [("keep",)]
    assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    assert not conn.execute("PRAGMA foreign_key_check").fetchall()

    def compete(name: str) -> own.Writer | None:
        c = sqlite3.connect(path)
        try:
            with c:
                c.execute("BEGIN IMMEDIATE")
                return own.provision(
                    c, own.Account(network="simulation", owner=name), "v1", 1, 500
                )
        except Conflict as exc:
            assert str(exc) == "owner_exists"
            return None
        finally:
            c.close()

    with ThreadPoolExecutor(2) as workers:
        winners = [i for i in workers.map(compete, ["wallet", "WALLET"]) if i]
    assert len(winners) == 1
    old = winners[0]
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        with pytest.raises(Conflict, match="entries_paused"):
            own.authorize(conn, old, 4, effect="open")
        with pytest.raises(Conflict, match="quiescent"):
            own.fence(conn, old, 5, stopped=False)
        current = own.fence(conn, old, 6, stopped=True)
        with pytest.raises(Conflict, match="owner_changed"):
            own.authorize(conn, old, 6, effect="protect")
        with pytest.raises(Conflict, match="stale_revision"):
            own.authorize(conn, current, 6, version=0)
        assert own.authorize(conn, current, 8)["generation"] == 1
        own.advance(conn, current, 9, incident="test")
        with pytest.raises(Conflict, match="net_increase_forbidden"):
            own.authorize(conn, current, 10, effect="exit", increases_net=True)
        own.authorize(conn, current, 500, effect="exit")
    with sqlite3.connect(tmp_path / "restore.db") as restore:
        conn.backup(restore)
        assert restore.execute("SELECT state FROM pool_owners").fetchone() == (
            "reduce_only",
        )
        assert not restore.execute("PRAGMA foreign_key_check").fetchall()
    conn.close()


@pytest.mark.parametrize("mode", ["pool", "", "invalid"])
def test_both_scanners_and_venue_gate_have_no_incumbent_fallback(
    mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from forven import probation, scanner
    from forven.portfolio.guards import entry_hold

    monkeypatch.setenv("FORVEN_ALLOCATION_MODE", mode)
    hold = own.incumbent_hold()
    assert hold and probation.entry_permission("S1") == (hold, 0.0, None)
    assert entry_hold(lambda: pytest.fail("unexpected database access")) == hold
    assert scanner._strict_live_size("BTC", 1, 1, 100000, probation=None) == (
        None,
        hold,
    )
    with pytest.raises(scanner.LiveOpenRefused, match=hold):
        scanner._execute_direct("open", "x", "S1", "BTC", "long", 1, 100000)


class RecordingClose:
    """Synthetic signed effects and status replies. No credentials or venue connections."""

    base_url = "https://fixture.invalid"

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.routed = "book-a"
        self.status: dict | None = None
        self.submission_error: Exception | None = None

    def acquire(self, testnet: bool, *, vault_address: str | None = None) -> tuple:
        assert not testnet and vault_address == self.routed
        self.calls.append(("acquire", vault_address))
        return self, self, vault_address

    def order(self, asset: str, buy: bool, size: float, price: float, terms: dict,
              *, reduce_only: bool, cloid: object) -> dict:
        from forven.db import get_db

        with get_db() as conn:
            marker = json.loads(conn.execute("SELECT signal_data FROM trades WHERE id='M1'").fetchone()[0])
        assert marker["pending_close_reconcile"]
        assert marker["pending_maker_close"]["client_id"] == str(cloid)
        tif = terms["limit"]["tif"]
        self.calls.append((tif, asset, buy, size, reduce_only))
        if self.submission_error and tif == "Alo":
            raise self.submission_error
        row = ({"resting": {"oid": 42}} if tif == "Alo"
               else {"filled": {"cloid": str(cloid), "avgPx": "100", "totalSz": str(size)}})
        return {"status": "ok", "response": {"data": {"statuses": [row]}}}

    def cancel(self, coin: str, oid: int) -> dict:
        self.calls.append(("cancel", coin, oid))
        return {"status": "ok"}

    def query_order_by_oid(self, address: str, oid: int) -> dict | None:
        self.calls.append(("lookup", address, oid))
        return self.status

    def query_order_by_cloid(self, address: str, cloid: object) -> dict | None:
        self.calls.append(("lookup_client", address, str(cloid)))
        return self.status

    def close(self) -> dict:
        from forven.exchange import hyperliquid as hl

        return hl.close_position("BTC", 2, "sell", testnet=False, vault_address=self.routed,
                                 maker_first=True, maker_trade_id="M1")


@pytest.fixture
def recording_close(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> RecordingClose:
    from forven.db import get_db
    from forven.exchange import hyperliquid as hl

    def offline(*args: Any, **kwargs: Any) -> None:
        pytest.fail("A recording close attempted a network connection")

    monkeypatch.setattr("socket.socket.connect", offline)
    monkeypatch.setattr("socket.create_connection", offline)
    with get_db() as conn:
        conn.execute("""INSERT INTO trades(id,strategy,strategy_id,asset,direction,size,entry_price,
                        fill_entry_price,status,execution_type,signal_data,opened_at)
                        VALUES('M1','S','S','BTC','long',2,90,90,'OPEN','live',
                        '{"stop_loss":80,"entry_fee_usd":0.08,"exchange_stop_order_id":"832"}','2024-01-01')""")
        conn.execute("""INSERT INTO portfolio_positions(trade_id,asset,direction,strategy,strategy_id,
                        risk_pct,entry_price,execution_type) VALUES('M1','BTC','long','S','S',0.5,90,'live')""")
    recorder = RecordingClose()

    def retire(
        asset: str, *, testnet: bool, vault_address: str | None, only_oids: set[str],
        expected_wallet: tuple[bool, str] | None = None,
    ) -> list:
        if expected_wallet:
            from forven.exchange.entry_guard import account_tag

            assert expected_wallet == (testnet, account_tag(vault_address or recorder.routed))
        recorder.calls.append(("retire", asset, testnet, vault_address, only_oids))
        return []

    monkeypatch.delenv("FORVEN_ALLOW_MAINNET", raising=False)
    monkeypatch.setenv("FORVEN_ALLOCATION_MODE", "slots")
    monkeypatch.setattr(hl, "resolve_configured_testnet", lambda flag: flag)
    monkeypatch.setattr(hl, "_get_public_info_client", lambda testnet: recorder)
    monkeypatch.setattr(hl, "_configured_main_wallet", lambda: recorder.routed)
    monkeypatch.setattr(hl, "get_positions", lambda **kwargs: {"positions": []})
    monkeypatch.setattr("forven.live_netting.active_for", lambda vault: False)
    monkeypatch.setattr("forven.trade_state._notify_live_trade_closed", lambda *a, **kw: None)
    monkeypatch.setattr("forven.scanner._resolve_hyperliquid_testnet", lambda: False)
    monkeypatch.setattr("forven.scanner.cancel_reduce_only_orders_for_asset", retire)
    monkeypatch.setattr("forven.scanner._resolve_trade_vault_address", lambda *a, **kw: recorder.routed)
    monkeypatch.setattr(hl, "_exchange_for_trading", recorder.acquire)
    monkeypatch.setattr(hl, "_install_monotonic_nonce", lambda: None)
    monkeypatch.setattr(hl, "hl_trade_breaker", Mock(can_execute=lambda: True))
    monkeypatch.setattr(hl, "get_all_mids", lambda testnet: {"BTC": 100})
    monkeypatch.setattr(hl, "quantize_size", lambda asset, size, url: size)
    monkeypatch.setattr(hl, "round_to_tick", lambda price, asset, url: price)
    monkeypatch.setattr("forven.portfolio.execution.latest_quote", lambda *args: None)
    monkeypatch.setattr("forven.exchange.liquidity.fetch_l2_book", lambda asset: ([{"px": 99}], [{"px": 101}]))
    # Advance the ALO timeout without sleeping or altering the process clock.
    clock = iter(range(0, 1000, 10))
    monkeypatch.setattr(hl, "time", SimpleNamespace(
        monotonic=lambda: next(clock), sleep=lambda *args: None, time_ns=time.time_ns, monotonic_ns=time.monotonic_ns,
    ))
    return recorder


def _terminal(status: str, remainder: float) -> dict:
    return {"status": "order", "order": {"status": status, "order": {
        "oid": 42, "coin": "BTC", "side": "A", "origSz": "2", "sz": str(remainder),
        "reduceOnly": True, "avgPx": "101",
    }}}


@pytest.mark.parametrize(("status", "remainder"), [("canceled", 1.5), ("filled", 0.0)])
def test_maker_close_honors_confirmed_partial_and_cancel_race(
    recording_close: RecordingClose, status: str, remainder: float,
) -> None:
    rec = recording_close
    rec.status = _terminal(status, remainder)
    result = rec.close()
    assert result["filled_size"] == 2.0
    expected = [("acquire", "book-a"), ("Alo", "BTC", False, 2.0, True), ("cancel", "BTC", 42),
                ("lookup", "book-a", 42)]
    if remainder:
        expected.append(("Ioc", "BTC", False, remainder, True))
        assert result["exit_price"] == pytest.approx(100.25)
    assert rec.calls == expected


def test_unknown_cancel_never_dispatches_an_ioc(recording_close: RecordingClose) -> None:
    result = recording_close.close()
    assert result["error"] and result["execution_mode"] == "maker_unconfirmed"
    assert [call[0] for call in recording_close.calls] == ["acquire", "Alo", "cancel", "lookup", "lookup", "lookup"]


def test_maker_close_keeps_acquired_account_when_configuration_changes(
    recording_close: RecordingClose, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rec = recording_close
    order = rec.order

    def switch(*args: Any, **kwargs: Any) -> dict:
        reply = order(*args, **kwargs)
        rec.routed = "book-b"
        return reply

    monkeypatch.setattr(rec, "order", switch)
    result = rec.close()
    assert result["execution_mode"] == "maker_unconfirmed"
    assert [c for c in rec.calls if c[0] == "acquire"] == [("acquire", "book-a")]
    assert [c for c in rec.calls if c[0] == "lookup"] == [("lookup", "book-a", 42)] * 3


def test_stale_writer_cannot_cancel_or_fallback(
    recording_close: RecordingClose, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rec = recording_close
    order = rec.order

    def fence(*args: Any, **kwargs: Any) -> dict:
        reply = order(*args, **kwargs)
        monkeypatch.setenv("FORVEN_ALLOCATION_MODE", "pool")
        return reply

    monkeypatch.setattr(rec, "order", fence)
    assert rec.close()["execution_mode"] == "maker_unconfirmed"
    assert [c[0] for c in rec.calls if c[0] != "lookup"] == ["acquire", "Alo"]
    with pytest.raises(RuntimeError, match=own.incumbent_hold()):
        rec.close()


@pytest.mark.parametrize("case", ["lost", "malformed", "unrecognized", "lost429", "missing_remaining",
                                  "wrong_oid", "wrong_side", "invalid_quantity", "false_fill"])
def test_ambiguous_maker_result_never_retries_or_falls_through(
    recording_close: RecordingClose, case: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rec = recording_close
    rec.status = _terminal("canceled", 2.0)
    details = rec.status["order"]["order"]
    if case == "lost":
        rec.submission_error = TimeoutError("lost maker reply")
    elif case == "malformed":
        order = rec.order

        def damaged(*args: Any, **kwargs: Any) -> dict:
            order(*args, **kwargs)
            return {}

        monkeypatch.setattr(rec, "order", damaged)
    elif case == "unrecognized":
        rec.status["order"]["status"] = "unknownStatus"
    elif case == "lost429":
        rec.submission_error = TimeoutError("timed out waiting for order 4290000")
    elif case == "missing_remaining":
        del details["sz"]
    elif case == "wrong_oid":
        details["oid"] = 43
    elif case == "wrong_side":
        details["side"] = "B"
    elif case == "false_fill":
        rec.status["order"]["status"] = "filled"
    else:
        details["sz"] = "nan"
    assert rec.close()["execution_mode"] == "maker_unconfirmed"
    assert rec.close()["execution_mode"] == "maker_unconfirmed"
    assert [c[0] for c in rec.calls if c[0] in ("Alo", "Ioc")] == ["Alo"]


def _drive_close() -> dict:
    from forven import scanner

    return scanner._execute_direct("close", "M1", "S", "BTC", "long", 2, 100, close_reason="signal")


def _read_marker(*, age: bool = False) -> tuple[dict, dict]:
    from forven.db import get_db

    with get_db() as conn:
        if age:
            conn.execute("""UPDATE trades SET signal_data=json_set(signal_data, '$.pending_close_reconcile_at',
                            '2024-01-01T00:00:00+00:00') WHERE id='M1'""")
        row = dict(conn.execute("SELECT * FROM trades WHERE id='M1'").fetchone())
    return row, json.loads(row["signal_data"])


def _read_slice() -> tuple[dict, dict]:
    from forven.db import get_db

    with get_db() as conn:
        children = conn.execute("SELECT * FROM trades WHERE id!='M1'").fetchall()
        assert conn.execute("SELECT COUNT(*) FROM portfolio_positions WHERE trade_id='M1'").fetchone()[0] == 1
    assert len(children) == 1
    child = dict(children[0])
    row, details = _read_marker()
    audit = details["partial_closes"]
    assert len(audit) == 1 and audit[0]["child_id"] == child["id"]
    assert child["status"] == "CLOSED" and child["execution_type"] == "live"
    assert child["strategy_id"] == row["strategy_id"] and child["book"] == row["book"]
    assert details["exchange_stop_order_id"] == "832"
    assert details["entry_fee_usd"] == pytest.approx(.04)
    assert child["size"] == 1 and child["size"] + row["size"] == 2
    info = json.loads(child["signal_data"])
    assert info["partial_of"] == "M1" and info["partial_close"] and not info.get("pending_close_reconcile")
    assert info["entry_fee_usd"] == pytest.approx(.04)
    assert child["net_pnl_pct"] is None
    return child, info


def test_restart_keeps_uncertain_intent_even_after_netting_grace(
    recording_close: RecordingClose,
) -> None:
    from forven import live_netting, scanner

    rec = recording_close
    rec.submission_error = TimeoutError("reply lost")
    assert _drive_close()["_close_reconcile_state"] == "pending"
    _, signal = _read_marker(age=True)
    pending = signal["pending_maker_close"]
    assert pending["phase"] == "maker"
    live_netting._clear_stale_pending_closes([{"trade_id": "M1", "signal_data": signal}])
    assert live_netting._claim_close("M1") == "maker close requires reconciliation"
    assert _read_marker()[1]["pending_close_reconcile"]
    rec.routed = "book-b"
    assert scanner.sweep_pending_close_reconcile()["pending_count"] == 1
    assert not [c for c in rec.calls if c[0] == "lookup_client"]
    rec.routed = "book-a"
    assert scanner.sweep_pending_close_reconcile()["pending_count"] == 1
    assert ("lookup_client", "book-a", pending["client_id"]) in rec.calls
    rec.status = _terminal("canceled", 2)
    rec.status["order"]["order"]["cloid"] = "wrong"
    assert scanner.sweep_pending_close_reconcile()["pending_count"] == 1
    rec.status["order"]["order"]["cloid"] = pending["client_id"]
    assert scanner.sweep_pending_close_reconcile()["resolved_count"] == 1
    assert "pending_maker_close" not in _read_marker()[1]
    assert not _read_marker()[1].get("pending_close_reconcile")
    assert [c[0] for c in rec.calls if c[0] in ("Alo", "Ioc")] == ["Alo"]


@pytest.mark.parametrize("status", ["canceled", "filled"])
def test_reconcile_lost_ioc_uses_its_own_id_and_only_the_remaining_quantity(
    recording_close: RecordingClose, monkeypatch: pytest.MonkeyPatch, status: str,
) -> None:
    from forven import scanner

    rec = recording_close
    rec.status = _terminal("canceled", 1.5)
    rec.status["order"]["order"].update(fee="-0.01", feeToken="USDC")
    order = rec.order

    def lose_ioc(*args: Any, **kwargs: Any) -> dict:
        response = order(*args, **kwargs)
        if rec.calls[-1][0] == "Ioc":
            raise TimeoutError("lost fallback reply")
        return response

    monkeypatch.setattr(rec, "order", lose_ioc)
    assert _drive_close()["_close_reconcile_state"] == "pending"
    _, signal = _read_marker(age=True)
    pending = signal["pending_maker_close"]
    assert pending["phase"] == "ioc" and pending["prior_filled"] == .5 and pending["units"] == 1.5
    assert scanner.sweep_pending_close_reconcile()["pending_count"] == 1
    rec.status = _terminal(status, 1 if status == "canceled" else 0)
    rec.status["order"]["order"].update(oid=43, origSz="1.5", avgPx="99", cloid=pending["client_id"],
                                         fee="0.045", feeToken="USDC")
    assert scanner.sweep_pending_close_reconcile()["resolved_count"] == 1
    row, current = _read_marker()
    assert not current.get("pending_close_reconcile") and "pending_maker_close" not in current
    if status == "canceled":
        assert row["status"] == "OPEN" and row["size"] == 1
        assert current["partial_close_filled"] == 1 and current["stop_loss"] == 80
        child, info = _read_slice()
        assert child["fill_exit_price"] == 100 and child["pnl_usd"] == 10
        assert info["exit_fee_usd"] == pytest.approx(.035)
        assert [leg["oid"] for leg in info["maker_close_legs"]] == [42, 43]
        assert not [c for c in rec.calls if c[0] == "retire"]
    else:
        assert row["status"] == "CLOSED" and row["fill_exit_price"] == pytest.approx(99.5)
        assert current["exit_fee_usd"] == pytest.approx(.035)
        assert [c for c in rec.calls if c[0] == "retire"] == [("retire", "BTC", False, None, {"832"})]
    scanner.sweep_pending_close_reconcile()
    assert [c[0] for c in rec.calls if c[0] in ("Alo", "Ioc")] == ["Alo", "Ioc"]


def test_recovery_requires_matched_unique_execution_prices(recording_close: RecordingClose) -> None:
    from forven import scanner

    rec = recording_close
    assert _drive_close()["_close_reconcile_state"] == "pending"
    _read_marker(age=True)
    rec.status = _terminal("filled", 0)
    del rec.status["order"]["order"]["avgPx"]
    fill = {"coin": "BTC", "side": "A", "oid": 42, "px": "101", "sz": "1", "tid": 1,
            "fee": "-0.001", "feeToken": "USDC"}
    rec.user_fills = Mock(return_value=[fill, fill])
    assert scanner.sweep_pending_close_reconcile()["pending_count"] == 1
    rec.user_fills.return_value = [fill, {**fill, "tid": 2, "px": "102"}]
    assert scanner.sweep_pending_close_reconcile()["resolved_count"] == 1
    assert _read_marker()[0]["fill_exit_price"] == pytest.approx(101.5)
    assert _read_marker()[1]["exit_fee_usd"] == pytest.approx(-.002)


@pytest.mark.parametrize("case", ["changed_during_read", "netted"])
def test_recovery_never_retires_unowned_protection(
    recording_close: RecordingClose, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    from forven import scanner

    rec = recording_close
    assert _drive_close()["_close_reconcile_state"] == "pending"
    _read_marker(age=True)
    rec.status = _terminal("filled", 0)
    if case == "changed_during_read":
        lookup = rec.query_order_by_oid

        def move(address: str, oid: int) -> dict | None:
            rec.routed = "book-b"
            return lookup(address, oid)

        monkeypatch.setattr(rec, "query_order_by_oid", move)
        assert scanner.sweep_pending_close_reconcile()["pending_count"] == 1
        assert _read_marker()[0]["status"] == "OPEN"
    else:
        monkeypatch.setattr("forven.live_netting.active_for", lambda vault: True)
        assert scanner.sweep_pending_close_reconcile()["resolved_count"] == 1
        assert _read_marker()[0]["status"] == "CLOSED"
    assert not [c for c in rec.calls if c[0] == "retire"]


def test_account_changed_before_fallback_never_receives_an_ioc(
    recording_close: RecordingClose, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rec = recording_close
    rec.status = _terminal("canceled", 1.5)
    lookup = rec.query_order_by_oid

    def move(address: str, oid: int) -> dict | None:
        rec.routed = "book-b"
        return lookup(address, oid)

    monkeypatch.setattr(rec, "query_order_by_oid", move)
    assert _drive_close()["_close_reconcile_state"] == "pending"
    assert not [c for c in rec.calls if c[0] == "Ioc"]


def test_explicit_maker_rejection_allows_one_reduce_only_ioc(
    recording_close: RecordingClose, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rec = recording_close
    order = rec.order

    def reject(*args: Any, **kwargs: Any) -> dict:
        response = order(*args, **kwargs)
        if rec.calls[-1][0] == "Alo":
            return {"status": "ok", "response": {"data": {"statuses": [{"error": "post only refused"}]}}}
        return response

    monkeypatch.setattr(rec, "order", reject)
    assert _drive_close()["_close_reconcile_state"] == "confirmed"
    assert rec.calls[-1] == ("Ioc", "BTC", False, 2.0, True)


def test_partial_ioc_releases_only_the_registered_residual(
    recording_close: RecordingClose, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rec = recording_close
    rec.status = _terminal("canceled", 1.5)
    rec.status["order"]["order"].update(fee="-0.01", feeToken="USDC")
    order = rec.order

    def partial(*args: Any, **kwargs: Any) -> dict:
        response = order(*args, **kwargs)
        if rec.calls[-1][0] == "Ioc":
            response["response"]["data"]["statuses"][0]["filled"]["totalSz"] = ".5"
        return response

    monkeypatch.setattr(rec, "order", partial)
    assert _drive_close()["_close_reconcile_state"] == "partial"
    row, info = _read_marker()
    assert row["size"] == 1 and row["status"] == "OPEN" and info["stop_loss"] == 80
    assert not info.get("pending_close_reconcile") and "pending_maker_close" not in info
    child, details = _read_slice()
    assert child["fill_exit_price"] == pytest.approx(100.5) and child["pnl_usd"] == pytest.approx(10.5)
    assert [leg["fee_usd"] for leg in details["maker_close_legs"]] == [-0.01, None]
    assert "exit_fee_usd" not in details


def test_maker_residual_below_tolerance_stays_open_and_protected(
    recording_close: RecordingClose, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rec = recording_close
    rec.status = _terminal("canceled", 1.5)
    order = rec.order

    def partial(*args: Any, **kwargs: Any) -> dict:
        response = order(*args, **kwargs)
        if rec.calls[-1][0] == "Ioc":
            response["response"]["data"]["statuses"][0]["filled"]["totalSz"] = "1.4999999999"
        return response

    monkeypatch.setattr(rec, "order", partial)
    assert _drive_close()["_close_reconcile_state"] == "partial"
    row, info = _read_marker()
    assert row["size"] == 1e-10 and info["partial_close_residual"] == 1e-10
    assert row["status"] == "OPEN" and info["exchange_stop_order_id"] == "832"


def test_unconfirmed_close_holds_operator_retry_and_flat_snapshot(recording_close: RecordingClose) -> None:
    from forven.api_domains import trading
    from forven.exchange.risk import settle_verified_flat_trade

    rec = recording_close
    rec.submission_error = TimeoutError("lost response")
    assert _drive_close()["_close_reconcile_state"] == "pending"
    row, marker = _read_marker(age=True)
    result = trading.force_close_trade("M1", SimpleNamespace(reason="retry"))
    assert not result["ok"] and result["pending_close_reconcile"] and "original" in result["error"]
    trading._close_stale_open_trades(["M1"], "flat", {"BTC": 110}, observed_trades=[row])
    assert not settle_verified_flat_trade(
        row, testnet=False, account_address=rec.routed, close_reason="pending_close_reconcile_confirmed",
        unique_lot=False,
    )
    trade, current = _read_marker()
    assert trade["status"] == "OPEN" and trade["fill_exit_price"] is None
    assert current["pending_maker_close"] == marker["pending_maker_close"]
    assert [c[0] for c in rec.calls] == ["acquire", "Alo"]


@pytest.mark.parametrize("reason", ["kill_switch", "disaster_stop"])
def test_active_maker_claim_keeps_emergency_fill_settlement_available(
    recording_close: RecordingClose, reason: str,
) -> None:
    from forven.trade_state import close_trade_record

    recording_close.submission_error = TimeoutError("lost response")
    assert _drive_close()["_close_reconcile_state"] == "pending"
    result = close_trade_record("M1", exit_price=81, fill_exit_price=81, close_reason=reason,
                                close_price_source="kill_switch_close" if reason == "kill_switch" else "netting_disaster_stop")
    assert result["updated"] and result["exit_price"] == 81
    trade, current = _read_marker()
    assert trade["status"] == "CLOSED" and current["close_reason"] == reason
    assert "pending_maker_close" not in current and current["last_maker_close"]["client_id"]


def test_partial_commit_failure_keeps_the_original_order_claim(
    recording_close: RecordingClose, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import scanner
    from forven.db import get_db

    rec = recording_close
    rec.status = _terminal("canceled", 1.5)
    order = rec.order

    def partial(*args: Any, **kwargs: Any) -> dict:
        response = order(*args, **kwargs)
        if rec.calls[-1][0] == "Ioc":
            response["response"]["data"]["statuses"][0]["filled"].update(totalSz=".5", oid=43)
        return response

    monkeypatch.setattr(rec, "order", partial)
    # Fail only after SQLite inserts the child. The same transaction must
    # roll back the child, parent and marker without losing the order ID.
    with get_db() as conn:
        conn.execute("""CREATE TRIGGER reject_partial BEFORE UPDATE OF size ON trades
                       WHEN NEW.id='M1' AND NEW.size < 2 BEGIN SELECT RAISE(ABORT, 'busy'); END""")
    assert _drive_close()["_close_reconcile_state"] == "pending"
    row, marker = _read_marker(age=True)
    assert row["size"] == 2 and marker["pending_maker_close"]["phase"] == "ioc"
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 1
        conn.execute("DROP TRIGGER reject_partial")
    assert _drive_close()["_close_reconcile_state"] == "pending"
    rec.status = _terminal("canceled", 1)
    rec.status["order"]["order"].update(
        oid=43, origSz="1.5", avgPx="100", cloid=marker["pending_maker_close"]["client_id"],
    )
    assert scanner.sweep_pending_close_reconcile()["resolved_count"] == 1
    assert scanner.sweep_pending_close_reconcile()["resolved_count"] == 0
    assert _read_slice()[0]["pnl_usd"] == 10.5
    assert [c[0] for c in rec.calls if c[0] in ("Alo", "Ioc")] == ["Alo", "Ioc"]


def test_queued_signer_rechecks_the_original_close_account(
    recording_close: RecordingClose, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.exchange import hyperliquid as hl

    rec = recording_close

    class QueuedSigner:
        """Change wallets while this close is queued for signing."""

        def acquire(self, blocking: bool = True) -> bool:
            if rec.routed == "book-a":
                if not blocking:
                    return False
                rec.routed = "book-b"
            return True

        def release(self) -> None:
            pass

        def __enter__(self) -> None:
            assert self.acquire()

        def __exit__(self, *args: Any) -> None:
            self.release()

    monkeypatch.setattr(hl, "_HL_SUBMIT_LOCK", QueuedSigner())
    assert rec.close().get("error")
    assert not [c for c in rec.calls if c[0] in ("Alo", "Ioc")]
    assert "pending_maker_close" not in _read_marker()[1]


def test_queued_close_waits_for_the_original_maker_receipt(
    recording_close: RecordingClose, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import scanner

    rec = recording_close
    rec.submission_error = TimeoutError("lost maker reply")
    assert _drive_close()["_close_reconcile_state"] == "pending"
    _, original = _read_marker(age=True)

    # A queued execution intent previously went straight to an ordinary IOC.
    # That order can lack the client ID expected by the maker-specific fake.
    def record_ioc(
        asset: str, buy: bool, size: float, price: float, terms: dict, **kwargs: Any,
    ) -> dict:
        rec.calls.append((terms["limit"]["tif"], asset, buy, size, kwargs.get("reduce_only")))
        return {"status": "ok", "response": {"data": {"statuses": [{"error": "unexpected retry"}]}}}

    monkeypatch.setattr(rec, "order", record_ioc)
    monkeypatch.setattr(scanner, "_report_execution_failure", lambda **kwargs: None)
    result = scanner.execute_trade_intent({
        "action": "close", "trade_id": "M1", "strategy_id": "S", "asset": "BTC",
        "size": 2, "price": 100, "side": "long", "close_reason": "signal",
    })
    assert not result["ok"] and result["pending_close_reconcile"]
    assert _read_marker()[1]["pending_maker_close"] == original["pending_maker_close"]
    assert [c[0] for c in rec.calls if c[0] in ("Alo", "Ioc")] == ["Alo"]


def test_conflicting_resting_client_id_never_authorizes_cancel_or_ioc(
    recording_close: RecordingClose, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rec = recording_close
    rec.status = _terminal("canceled", 2)
    order = rec.order

    def wrong_client(*args: Any, **kwargs: Any) -> dict:
        reply = order(*args, **kwargs)
        if rec.calls[-1][0] == "Alo":
            reply["response"]["data"]["statuses"][0]["resting"]["cloid"] = "0x" + "f" * 32
        return reply

    monkeypatch.setattr(rec, "order", wrong_client)
    assert rec.close()["execution_mode"] == "maker_unconfirmed"
    claim = _read_marker()[1]["pending_maker_close"]
    assert claim["phase"] == "maker" and claim.get("oid") is None
    assert [c[0] for c in rec.calls if c[0] in ("Alo", "cancel", "Ioc")] == ["Alo"]


def test_late_full_maker_reply_preserves_an_emergency_settlement(
    recording_close: RecordingClose, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.trade_state import close_trade_record

    rec = recording_close
    order = rec.order

    def settle_before_reply(*args: Any, **kwargs: Any) -> dict:
        reply = order(*args, **kwargs)
        closed = close_trade_record(
            "M1", exit_price=81, fill_exit_price=81, close_reason="kill_switch", close_price_source="kill_switch_close",
        )
        assert closed["updated"]
        reply["response"]["data"]["statuses"] = [{"filled": {"oid": 42, "totalSz": "2", "avgPx": "100"}}]
        return reply

    monkeypatch.setattr(rec, "order", settle_before_reply)
    assert _drive_close()["_close_reconcile_state"] == "pending"
    trade, signal = _read_marker()
    assert trade["status"] == "CLOSED" and signal["close_reason"] == "kill_switch"
    assert trade["exit_price"] == trade["fill_exit_price"] == 81
    assert trade["pnl_usd"] == -18
    assert "pending_maker_close" not in signal
    assert [c[0] for c in rec.calls if c[0] in ("Alo", "Ioc")] == ["Alo"]


def test_metadata_update_preserves_a_concurrent_maker_hold(
    recording_close: RecordingClose, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import scanner

    rec = recording_close
    rec.submission_error = TimeoutError("lost maker reply")
    clean = scanner._clean_signal_data
    original = {}

    def concurrent_close(data: dict) -> dict:
        # The second writer completes during preparation of the first writer's
        # metadata. A merge based on a snapshot taken before that loses the hold.
        if data == {"monitor": "ping"}:
            assert rec.close()["execution_mode"] == "maker_unconfirmed"
            original.update(_read_marker()[1]["pending_maker_close"])
        return clean(data)

    monkeypatch.setattr(scanner, "_clean_signal_data", concurrent_close)
    assert scanner._update_trade_signal_data("M1", {"monitor": "ping"})
    assert rec.close()["execution_mode"] == "maker_unconfirmed"
    _, signal = _read_marker()
    assert signal["monitor"] == "ping" and signal["pending_maker_close"] == original
    assert [c[0] for c in rec.calls if c[0] in ("Alo", "Ioc")] == ["Alo"]


def _kernel_close(row: dict, reason: str) -> None:
    from forven import scanner

    action = SimpleNamespace(recorded={"_row": row}, trade={"exit_reason": reason, "exit_price": 101})
    scanner._kernel_close_live_trade("S", {"asset": "BTC"}, action)


@pytest.mark.parametrize("source", ["queued", "force", "manual", "partial", "kernel_stop"])
def test_ordinary_close_cannot_overtake_a_maker_after_reading_the_trade(
    recording_close: RecordingClose, monkeypatch: pytest.MonkeyPatch, source: str,
) -> None:
    from fastapi import HTTPException

    from forven import scanner
    from forven.api_domains import paper_control, trading

    rec = recording_close
    rec.submission_error = TimeoutError("lost maker reply")
    row, _ = _read_marker()
    original = {}
    order = rec.order

    def race_during_routing(trade_id: str, *, strict: bool = False) -> str:
        # The first worker read an OPEN lot. While it resolves the wallet, a
        # second worker claims that same lot and loses its signed ALO reply.
        if not original:
            assert rec.close()["execution_mode"] == "maker_unconfirmed"
            original.update(_read_marker()[1]["pending_maker_close"])
        return rec.routed

    def record_order(asset: str, buy: bool, size: float, price: float, terms: dict, **kwargs: Any) -> dict:
        if terms["limit"]["tif"] == "Alo":
            return order(asset, buy, size, price, terms, **kwargs)
        # Observe an unexpected unkeyed IOC too, before any receipt parsing.
        rec.calls.append((terms["limit"]["tif"], asset, buy, size, kwargs["reduce_only"]))
        return {"status": "ok", "response": {"data": {"statuses": [{"error": "unexpected IOC"}]}}}

    monkeypatch.setattr(rec, "order", record_order)
    monkeypatch.setattr(scanner, "_resolve_trade_vault_address", race_during_routing)
    monkeypatch.setattr(scanner, "_report_execution_failure", lambda *args, **kwargs: None)
    monkeypatch.setattr(trading, "_resolve_exchange_testnet", lambda: False)
    try:
        if source == "queued":
            scanner.execute_trade_intent({
                "action": "close", "trade_id": "M1", "strategy_id": "S", "asset": "BTC",
                "size": 2, "price": 100, "side": "long", "close_reason": "signal",
            })
        elif source == "force":
            trading.force_close_trade("M1", SimpleNamespace(reason="close"))
        elif source == "manual":
            paper_control._live_close_trade(row, close_reason="manual_close")
        elif source == "partial":
            paper_control._live_reduce(row, 1.)
        else:
            _kernel_close(row, "stop_loss")
    except HTTPException as exc:
        assert exc.status_code in (409, 502)
    except RuntimeError as exc:
        assert "unexpected IOC" in str(exc)
    assert [c[0] for c in rec.calls if c[0] in ("Alo", "Ioc", "retire")] == ["Alo"]
    current, signal = _read_marker()
    assert current["status"] == "OPEN" and current["size"] == 2 and signal["pending_close_reconcile"]
    assert original and signal["pending_maker_close"] == original and signal["exchange_stop_order_id"] == "832"


def test_immediate_maker_fill_never_retires_protection_on_a_changed_account(
    recording_close: RecordingClose, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rec = recording_close
    rec.status = _terminal("filled", 0)
    lookup = rec.query_order_by_oid

    def move(address: str, oid: int) -> dict | None:
        rec.routed = "book-b"
        return lookup(address, oid)

    monkeypatch.setattr(rec, "query_order_by_oid", move)
    _kernel_close(_read_marker()[0], "signal")
    assert ("lookup", "book-a", 42) in rec.calls
    assert not [c for c in rec.calls if c[0] == "retire" and c[3] != "book-a"]


@pytest.mark.parametrize("lost", [False, True], ids=["confirmed", "lost"])
def test_direct_ioc_owns_one_close_until_its_receipt_is_confirmed(
    recording_close: RecordingClose, monkeypatch: pytest.MonkeyPatch, lost: bool,
) -> None:
    from forven import scanner

    rec = recording_close
    submitted = []

    def direct_order(asset: str, buy: bool, size: float, price: float, terms: dict, **kwargs: Any) -> dict:
        rec.calls.append((terms["limit"]["tif"], asset, buy, size, kwargs["reduce_only"]))
        # This reader uses a different DB connection at the first signed effect.
        submitted.append((str(kwargs.get("cloid") or ""), _read_marker()[1].get("pending_maker_close")))
        if lost:
            raise TimeoutError("lost direct IOC reply")
        fill = {"filled": {"oid": 42, "totalSz": str(size), "avgPx": "101"}}
        return {"status": "ok", "response": {"data": {"statuses": [fill]}}}

    monkeypatch.setattr(rec, "order", direct_order)
    _kernel_close(_read_marker()[0], "stop_loss")
    assert len(submitted) == 1
    client, claim = submitted[0]
    assert client and claim and claim["client_id"] == client and claim["phase"] == "ioc"
    assert claim["units"] == 2 and claim["prior_filled"] == 0
    if lost:
        row, signal = _read_marker(age=True)
        assert row["status"] == "OPEN" and row["size"] == 2 and row["fill_exit_price"] is None
        assert signal["pending_maker_close"] == claim and signal["exchange_stop_order_id"] == "832"
        _kernel_close(row, "stop_loss")
        rec.status = _terminal("filled", 0)
        rec.status["order"]["order"]["cloid"] = "wrong"
        assert scanner.sweep_pending_close_reconcile()["pending_count"] == 1
        assert not [c for c in rec.calls if c[0] == "retire"]
        rec.status["order"]["order"]["cloid"] = client
        assert scanner.sweep_pending_close_reconcile()["resolved_count"] == 1
        assert scanner.sweep_pending_close_reconcile()["resolved_count"] == 0
        assert ("lookup_client", "book-a", client) in rec.calls
    row, signal = _read_marker()
    assert row["status"] == "CLOSED" and row["fill_exit_price"] == 101
    assert "pending_maker_close" not in signal and not signal.get("pending_close_reconcile")
    assert [c for c in rec.calls if c[0] in ("Alo", "Ioc")] == [("Ioc", "BTC", False, 2., True)]
    assert [c[4] for c in rec.calls if c[0] == "retire"] == [{"832"}]


@pytest.mark.parametrize("source", ["force", "manual", "reduction"])
@pytest.mark.parametrize("filled", [1., 2.])
def test_manual_ioc_books_only_its_own_confirmed_quantity(
    recording_close: RecordingClose, monkeypatch: pytest.MonkeyPatch, source: str, filled: float,
) -> None:
    from forven.api_domains import paper_control, trading

    rec = recording_close
    route = _read_marker()[0]
    monkeypatch.setattr(trading, "_resolve_exchange_testnet", lambda: False)
    monkeypatch.setattr(paper_control, "_resolve_open_trade", lambda session_id: ({}, route))
    monkeypatch.setattr(paper_control, "_refresh", lambda session_id: {})
    original = rec.order

    def fill(*args: Any, **kwargs: Any) -> dict:
        response = original(*args, **kwargs)
        receipt = response["response"]["data"]["statuses"][0]["filled"]
        receipt.update(totalSz=str(filled), fee="0.02", feeToken="USDC")
        return response

    monkeypatch.setattr(rec, "order", fill)
    if source == "force":
        result = trading.force_close_trade("M1", SimpleNamespace(reason="stop"))
        assert result["ok"] == (filled == 2)
    elif source == "manual":
        result = paper_control._live_close_trade(route, close_reason="manual_close") or {}
    else:
        result = paper_control.partial_close_paper_position("session", qty=filled)
    row, data = _read_marker()
    assert not result.get("pending_close_reconcile") and not data.get("pending_close_reconcile")
    assert "pending_maker_close" not in data and data["last_maker_close"]["phase"] == "ioc"
    assert [c for c in rec.calls if c[0] in ("Alo", "Ioc")] == [
        ("Ioc", "BTC", False, filled if source == "reduction" else 2., True),
    ]
    if filled == 1:
        assert row["status"] == "OPEN" and row["size"] == 1
        child, costs = _read_slice()
        assert child["source"] == "manual" and child["fill_exit_price"] == 100.
        assert data["partial_closes"][0]["requested_qty"] == (1 if source == "reduction" else 2)
        assert costs["funding_complete"] is False and costs["exit_fee_usd"] == .02
        assert not [c for c in rec.calls if c[0] == "retire"]
    else:
        assert row["status"] == "CLOSED" and data["exit_fee_usd"] == .02
        assert data["maker_close_legs"][0]["client_id"] == data["last_maker_close"]["client_id"]


def test_manual_reduction_cannot_settle_a_replaced_ioc(
    recording_close: RecordingClose, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import HTTPException

    from forven.api_domains import paper_control, trading
    from forven.db import get_db

    monkeypatch.setattr(trading, "_resolve_exchange_testnet", lambda: False)
    original = recording_close.order
    row, _ = _read_marker()
    monkeypatch.setattr(paper_control, "_resolve_open_trade", lambda session_id: ({}, row))

    def replaced(*args: Any, **kwargs: Any) -> dict:
        reply = original(*args, **kwargs)
        with get_db() as conn:
            conn.execute("""UPDATE trades SET signal_data=json_set(signal_data,
                '$.pending_maker_close.client_id', 'other') WHERE id='M1'""")
        return reply

    monkeypatch.setattr(recording_close, "order", replaced)
    with pytest.raises(HTTPException) as held:
        paper_control.partial_close_paper_position("session", qty=1.)
    assert held.value.status_code == 409
    row, data = _read_marker()
    assert row["status"] == "OPEN" and row["size"] == 2
    assert data["pending_maker_close"]["client_id"] == "other" and not data.get("partial_closes")
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 1
